"""WP-PDI-1/2: native admission of Project Document Intelligence publications (PDI-PLAT-01-08).

The producer publishes immutable INDEX, ENRICHMENT and CONTENT generations into
the files workspace under a registered project root and commits one small current
pointer per kind (PDI-PUB v1.0.0): `INDEX/CURRENT/publication.json`,
`ENRICHMENT/CURRENT/publication.json` and `CONTENT/manifest.json`. This
service observes those pointers, validates the exact bytes they name, and admits
them into the `knowledge.project_document_*` catalog. It reads through the
composed `FileWorkspaceStore` (the same contained, version-pinned store the other
cycles steps read), never a host path, and it never writes the workspace. It
calls no model.

**Registration** (`register`, PLAT-01). A (Principal, project) registration
names the workspace and project root; the root's `registry.json` must validate,
name this project and this root, and the Principal must own the project. Every
kind starts disabled; `set_enabled` switches one kind.

**One pass** (`run`, PLAT-03) visits each enabled (registration, kind) unit,
INDEX before ENRICHMENT, at most `max_units`; each unit is isolated -- whatever
fails in it is a count and a durable failure on its own kind state, and the pass
goes on. Per unit:

1. *Observe.* `stat` the kind's `CURRENT/publication.json`. Absent is
   `not_published` (never a deletion). A pointer whose version and publication
   equal the ones already admitted is `unchanged`: nothing is read.
2. *Stability.* Two consecutive polls must see the same size and version token
   (`IngestionLifecycle`'s rule, remembered durably on the kind state, so the
   first poll after start is one observation). A unit whose last failure was
   on this same pointer version waits for its `next_attempt_at` (bounded
   exponential backoff); a new pointer version is attempted at once. Every
   failure after the `stat`, an unexpected (`internal_error`) one included, is
   recorded against that pointer version, so the backoff always holds. A
   symlinked or non-regular pointer is `pointer_unsafe`; an oversized one is
   `pointer_too_large`, refused before anything about it is recorded.
3. *Validate outside the database.* Read the pointer, envelope, the generation's
   registry copy and every artifact through `open_download(expected_version=)`,
   streaming and hashing each one, every size bounded by `max_artifact_bytes`,
   a referenced artifact's stat'd length checked against its envelope before
   it is read, and the unit's total bounded by `max_unit_bytes`.
   The checks are `domain.project_documents.contract`'s. An ENRICHMENT names
   its exact INDEX dependency; if that INDEX is not yet admitted (the empty
   database case) it is read from its registered same-project path, validated
   in full and admitted `dependency_only` -- no head, presence or projection
   moves -- and the enrichment is then joined against it. Nothing else
   historical is ever scanned.
4. *Promote.* One transaction stores the generation (if new) and activates it
   (`SqlProjectDocumentStore.activate`): the head compare-and-swap against the
   head read before validation, a refusal of a generation older than the active
   one, the pointer recheck just before the flip, presence, the current join and
   the projection. Any outcome but `activated` rolls it all back, except
   `older_than_active`: PDI-PUB section 9 makes an older pointer history only,
   so the generation stays stored `dependency_only`, no head moves, and the
   kind state records `superseded` for that exact pointer version -- terminal,
   not a failure, and the next poll of the same version reads nothing.
5. *Reconcile.* After commit the pointer is `stat`ed again; a pointer that moved
   is recorded `pending_reason = pointer_advanced`, and the next poll converges.

The admission of a generation already stored (a dependency becoming current)
re-reads no payload: its stored envelope digest must equal the pointer's.

**CONTENT** (WP-PDI-2, PLAT-07/08) uses the same unit, lock, backoff and
failure isolation, after ENRICHMENT in the pass. A CONTENT generation names its
capture INDEX (admitted `dependency_only` when absent, never activated) and its
predecessor content generation (none for the first), which the pointer's
`previous_publication_id` must name. A pass walks the predecessors back to the
active CONTENT head reading envelopes only (`content.resolve_chain`: a fork, a
cycle, a gap or more than `max_chain_depth` unadmitted generations fails the
unit and keeps the good head), then admits the OLDEST pending prefix: at most
`generations_per_pass` generations, stopping before the one whose declared
artifact bytes would pass `max_unit_bytes` (a first generation over the budget
alone is refused `publication_too_large`, recorded against the pointer version
with the usual backoff). One transaction stores the prefix, streaming each
generation one object at a time (metadata, version key, payload digest, bounded
gzip passages, classification; a re-published object must equal the stored one
byte for byte; its exact source version observed in the capture INDEX; one
source hash per source version), binds every delta row to its object, and
applies the deltas in chain order (`SqlProjectDocumentStore.activate` with
`chain`). The head moves to the prefix's last generation -- each a valid
historical state -- and the pointer is reached over later passes (`advanced`
until then). Memory is bounded by one object, never by the chain. Only the
objects the deltas name are read or touched: nothing rescans prior content.
The CONTENT head never moves the INDEX or ENRICHMENT heads.

**Status** (`status`) answers, per kind, the observed pointer, the active and
dependency ids, the readiness and the durable attempt state, the coverage of
the dependency join and the active-index rejoin, and the CONTENT head, chain
depth, object, current and coverage figures. `current_passages` and
`historical_passages` are the internal evidence reads WP-PDI-3 exposes;
`withhold` is the operator's sticky `access_revoked` / `out_of_scope`.

Counts and codes only leave this module; never a path, a name or a row.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final, Protocol

from my_pa.contracts.ports import (
    FileWorkspaceEntry,
    FileWorkspaceStore,
    FileWorkspaceUnavailableError,
)
from my_pa.domain.files.errors import FilesDomainError, FilesRefusal
from my_pa.domain.files.versions import EntryKind
from my_pa.domain.files.vocabulary import FilesReason
from my_pa.domain.project_documents import content, contract
from my_pa.domain.project_documents.catalog import (
    ActivationOutcome,
    AdmissionRecord,
    ContentObject,
    ContentStatus,
    CoverageCounts,
    Head,
    KindState,
    KnownObject,
    PassageEvidence,
    PointerRef,
    PointerState,
    Registration,
    ValidatedGeneration,
)
from my_pa.domain.project_documents.content import ContentLimits, ObjectIdentity
from my_pa.domain.project_documents.contract import (
    ContractError,
    ContractFailure,
    PublicationKind,
    Registry,
)
from my_pa.domain.project_documents.health import (
    POLICY_NOT_APPROVED,
    PRESERVE,
    RetentionPlan,
    RetentionRefusedError,
    plan_retention,
)
from my_pa.domain.project_documents.inventory import map_change_event

__all__ = [
    "DEFAULT_MAX_ARTIFACT_BYTES",
    "DEFAULT_MAX_UNITS",
    "DEFAULT_MAX_UNIT_BYTES",
    "AdmissionReport",
    "AdmissionSettings",
    "KindStatus",
    "ProjectDocumentAdmission",
    "ProjectDocumentStore",
    "ProjectStatus",
    "RegistrationRefusedError",
    "StatusSource",
    "project_status",
]

#: The largest single artifact read (a real producer library TSV is about 9 MB).
DEFAULT_MAX_ARTIFACT_BYTES: Final = 128 * 1024 * 1024
#: The most bytes one unit reads in total (every artifact of a generation and of
#: its dependency), so an oversized publication cannot exhaust the cycles process.
DEFAULT_MAX_UNIT_BYTES: Final = 512 * 1024 * 1024
#: The most (registration, kind) units one pass visits.
DEFAULT_MAX_UNITS: Final = 20
#: A pointer is a few hundred bytes; anything past this is not one.
MAX_POINTER_BYTES: Final = 64 * 1024
#: Kinds in pass order: an INDEX goes first so a same-pass ENRICHMENT rejoins it
#: and a same-pass CONTENT finds its capture INDEX already admitted.
KIND_ORDER: Final = (PublicationKind.INDEX, PublicationKind.ENRICHMENT, PublicationKind.CONTENT)

#: Each kind's current pointer, relative to the project root (PDI-PUB section 3).
POINTER_PATHS: Final = {
    PublicationKind.INDEX: "INDEX/CURRENT/publication.json",
    PublicationKind.ENRICHMENT: "ENRICHMENT/CURRENT/publication.json",
    PublicationKind.CONTENT: "CONTENT/manifest.json",
}
#: Operator withholding states (`withhold`).
WITHHOLD_STATES: Final = frozenset({"access_revoked", "out_of_scope"})
#: A pointer the workspace refuses to address as a plain file (a symlink or other
#: non-regular entry on its path): a durable `pointer_unsafe` failure.
_UNSAFE_POINTER_REASONS: Final = frozenset(
    {FilesReason.UNSUPPORTED_ENTRY, FilesReason.INVALID_PATH}
)
#: The terminal outcome of a pointer naming a generation older than the active
#: head (PDI-PUB section 9: history only). Tied to that pointer version.
SUPERSEDED: Final = "superseded"


class ProjectDocumentStore(Protocol):
    """The slice of `infrastructure.persistence.project_documents` this service uses."""

    def owns_project(self, principal_id: str, project_id: str) -> bool: ...

    def registration(self, principal_id: str, project_id: str) -> Registration | None: ...

    def registrations(self, principal_id: str) -> list[Registration]: ...

    def register(
        self,
        principal_id: str,
        registration: Registration,
        kinds: Sequence[PublicationKind],
        now: datetime,
    ) -> None: ...

    def set_enabled(
        self,
        principal_id: str,
        project_id: str,
        kind: PublicationKind,
        enabled: bool,
        now: datetime,
    ) -> bool: ...

    def clear_retry(
        self, principal_id: str, project_id: str, kind: PublicationKind, now: datetime
    ) -> bool: ...

    def kind_states(
        self, principal_id: str, project_id: str
    ) -> dict[PublicationKind, KindState]: ...

    def record_observation(
        self,
        principal_id: str,
        project_id: str,
        kind: PublicationKind,
        *,
        state: PointerState,
        now: datetime,
        version: str | None = None,
        size: int | None = None,
        sha256: str | None = None,
        publication_id: str | None = None,
        pending_reason: str | None = None,
    ) -> None: ...

    def record_success(
        self, principal_id: str, project_id: str, kind: PublicationKind, now: datetime
    ) -> None: ...

    def record_failure(
        self,
        principal_id: str,
        project_id: str,
        kind: PublicationKind,
        *,
        code: str,
        publication_id: str | None,
        pointer_version: str | None,
        now: datetime,
        next_attempt_at: datetime,
    ) -> None: ...

    def head(self, principal_id: str, project_id: str, kind: PublicationKind) -> Head | None: ...

    def admission(
        self, principal_id: str, project_id: str, kind: PublicationKind, publication_id: str
    ) -> AdmissionRecord | None: ...

    def admission_by_id(
        self, principal_id: str, project_id: str, admission_id: str
    ) -> AdmissionRecord | None: ...

    def live_files(
        self, principal_id: str, project_id: str, admission_id: str
    ) -> dict[str, dict[str, str]]: ...

    def insert_admission(
        self,
        principal_id: str,
        project_id: str,
        generation: ValidatedGeneration,
        *,
        dependency_admission_id: str | None,
        now: datetime,
    ) -> str: ...

    def activate(
        self,
        principal_id: str,
        project_id: str,
        kind: PublicationKind,
        admission_id: str,
        *,
        expected_previous: str | None,
        pointer: PointerRef,
        recheck: Callable[[], bool],
        now: datetime,
        chain: Sequence[str] = (),
        partial: bool = False,
    ) -> ActivationOutcome: ...

    def insert_content_object(
        self,
        principal_id: str,
        project_id: str,
        admission_id: str,
        capture_index_admission_id: str,
        found: ContentObject,
        now: datetime,
    ) -> None: ...

    def insert_content_deltas(
        self,
        principal_id: str,
        project_id: str,
        admission_id: str,
        rows: Sequence[content.DeltaRow],
        version_keys: Sequence[str | None],
    ) -> None: ...

    def content_objects(
        self, principal_id: str, project_id: str, version_keys: Iterable[str]
    ) -> dict[str, KnownObject]: ...

    def content_source_hashes(
        self, principal_id: str, project_id: str, identities: Iterable[ObjectIdentity]
    ) -> dict[ObjectIdentity, set[str]]: ...

    def observed_files(
        self,
        principal_id: str,
        project_id: str,
        admission_id: str,
        identities: Iterable[ObjectIdentity],
    ) -> set[ObjectIdentity]: ...

    def withhold(
        self,
        principal_id: str,
        project_id: str,
        drive_id: str,
        item_id: str,
        presence: str,
        now: datetime,
    ) -> bool: ...

    def current_passages(
        self,
        principal_id: str,
        project_id: str,
        *,
        drive_id: str | None = None,
        item_id: str | None = None,
        selected_only: bool = True,
        limit: int = 100,
    ) -> list[PassageEvidence]: ...

    def historical_passages(
        self, principal_id: str, project_id: str, version_key: str, *, limit: int = 100
    ) -> list[PassageEvidence]: ...

    def content_status(self, principal_id: str, project_id: str) -> ContentStatus: ...

    def checkpoint(
        self, principal_id: str, project_id: str, now: datetime
    ) -> tuple[str | None, bool]: ...

    def rebuild_content(
        self, principal_id: str, project_id: str, *, from_checkpoint: bool, now: datetime
    ) -> int: ...

    def coverage(
        self,
        principal_id: str,
        project_id: str,
        *,
        index_id: str,
        enrichment_id: str,
        current_join: bool,
    ) -> CoverageCounts: ...

    def current_count(self, principal_id: str, project_id: str) -> int: ...

    def presence_counts(self, principal_id: str, project_id: str) -> dict[str, int]: ...

    def content_writer_claimed(self, principal_id: str, project_id: str) -> bool: ...

    def retention_counts(
        self, principal_id: str, project_id: str
    ) -> tuple[dict[str, int], dict[str, int]]: ...


#: A promotion policy (WP-PDI-12): evaluated inside the activation transaction,
#: after the head lock and before the head moves; a code refuses the promotion.
type PromotionPolicy = Callable[[ProjectDocumentStore], str | None]

type Sessions = Callable[[], AbstractContextManager[ProjectDocumentStore]]


class RegistrationRefusedError(Exception):
    """A refused registration or operator action; `code` is closed and quotes nothing."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class _UnitFailureError(Exception):
    """One unit's failure; `code` is the durable failure code."""

    def __init__(self, code: str, publication_id: str | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.publication_id = publication_id


class _RollbackError(Exception):
    def __init__(self, outcome: ActivationOutcome) -> None:
        super().__init__(outcome.value)
        self.outcome = outcome


@contextmanager
def _contract(prefix: str = "") -> Iterator[None]:
    """A contract violation as a unit failure (`dependency_` prefixed for a dependency)."""
    try:
        yield
    except ContractError as error:
        raise _UnitFailureError(prefix + error.code.value) from None
    except _UnitFailureError as failure:
        if prefix and not failure.code.startswith(prefix):
            raise _UnitFailureError(prefix + failure.code, failure.publication_id) from None
        raise


@dataclass(frozen=True, slots=True)
class _ContentPlan:
    """One pending CONTENT generation planned for this pass (envelope and capture INDEX)."""

    envelope: contract.Envelope
    path: str
    data: bytes
    dependency: AdmissionRecord
    index: str


def _content_predecessor(envelope: contract.Envelope) -> str | None:
    """A CONTENT envelope's predecessor generation (`None` for the first)."""
    return next((d for d in envelope.dependencies if d.startswith("cnt_")), None)


def _content_folders(envelope: contract.Envelope) -> dict[str, dict[str, contract.ArtifactRef]]:
    """The object folders a CONTENT envelope introduces: folder -> file -> its reference."""
    folders: dict[str, dict[str, contract.ArtifactRef]] = {}
    for ref in envelope.artifacts:
        if ref.name == contract.CONTENT_DELTA:
            continue
        parsed = contract.content_object_name(ref.name)
        if parsed is None:  # the envelope parser checked the shape; never reached
            raise ContractError(ContractFailure.ARTIFACT_UNSAFE)
        side, segment, key, file = parsed
        folders.setdefault(f"LIBRARIES/{side}/{segment}/{key}", {})[file] = ref
    return folders


@dataclass(frozen=True, slots=True)
class AdmissionSettings:
    max_artifact_bytes: int = DEFAULT_MAX_ARTIFACT_BYTES
    max_unit_bytes: int = DEFAULT_MAX_UNIT_BYTES
    max_units: int = DEFAULT_MAX_UNITS
    retry_base_seconds: int = 900
    retry_max_seconds: int = 86_400
    #: CONTENT bounds: decompression, rows, ratio, delta rows and chain walk.
    content: ContentLimits = field(default_factory=ContentLimits)


@dataclass(frozen=True, slots=True)
class AdmissionReport:
    """One pass: closed counts only."""

    counts: Counter[str]


@dataclass(frozen=True, slots=True)
class KindStatus:
    """One kind's observation, admission and attempt state."""

    kind: PublicationKind
    enabled: bool
    readiness: str
    pointer_state: PointerState
    observed_publication_id: str | None
    observed_at: datetime | None
    pending_reason: str | None
    active_publication_id: str | None
    active_admission_id: str | None
    activated_at: datetime | None
    dependency_publication_id: str | None
    dependency_state: str | None
    attempts: int
    last_attempt_at: datetime | None
    last_success_at: datetime | None
    last_failure_at: datetime | None
    failure_code: str | None
    next_attempt_at: datetime | None
    counts: Mapping[str, object]
    #: WP-PDI-3: the active generation's source sync observation (source freshness),
    #: its pointer commit (mirror age) and its native admission time (admission age).
    source_observed_utc: datetime | None = None
    committed_utc: datetime | None = None
    admitted_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ProjectStatus:
    """A registration's per-kind status and its coverage (WP-PDI-3 exposes it)."""

    project_id: str
    registry_revision: str
    kinds: Mapping[PublicationKind, KindStatus]
    dependency_join: CoverageCounts | None
    current_join: CoverageCounts | None
    current_files: int
    presence: Mapping[str, int] = field(default_factory=dict)
    content: ContentStatus | None = None


@dataclass(frozen=True, slots=True)
class _Unit:
    #: The pass's own server-resolved Principal (`run`'s argument), never caller input.
    principal: str
    registration: Registration
    kind: PublicationKind
    state: KindState
    store: FileWorkspaceStore
    now: datetime
    #: Bytes read so far in this unit (one cell, so the frozen unit can count).
    spent: list[int] = field(default_factory=lambda: [0])

    def charge(self, size: int, budget: int) -> None:
        """Count `size` bytes against the unit's total read budget."""
        if self.spent[0] + size > budget:
            raise _UnitFailureError("publication_too_large")
        self.spent[0] += size

    @property
    def project_id(self) -> str:
        return self.registration.project_id

    def path(self, relative: str) -> str:
        return f"{self.registration.project_root}/{relative}"

    @property
    def pointer_path(self) -> str:
        return self.path(POINTER_PATHS[self.kind])


#: Pointer states after which an active head is served but not `ready` (WP-PDI-7).
_UNSETTLED_POINTER: Final = frozenset(
    {PointerState.CHANGING, PointerState.NOT_PUBLISHED, PointerState.UNAVAILABLE}
)


def _readiness(state: KindState, head: Head | None) -> str:
    active = None if head is None else head.active_publication_id
    if active is None:
        return "failed" if state.failure_code else "not_admitted"
    if state.pending_reason == SUPERSEDED and not state.failure_code:
        return SUPERSEDED
    if (
        state.failure_code
        or state.pending_reason
        or state.pointer_publication_id not in (None, active)
        # WP-PDI-7: a pointer rewritten since the last stable observation may name a
        # newer generation, and a pointer gone or unreachable since activation says
        # nothing about the source; the active head stays served, never claimed ready.
        or state.pointer_state in _UNSETTLED_POINTER
    ):
        return "stale"
    return "ready"


class ProjectDocumentAdmission:
    """Registration, the admission pass and the status read (module docstring)."""

    def __init__(
        self,
        *,
        stores: Callable[[str], FileWorkspaceStore],
        sessions: Sessions,
        settings: AdmissionSettings,
        clock: Callable[[], datetime],
    ) -> None:
        self._stores = stores
        self._sessions = sessions
        self._settings = settings
        self._clock = clock

    # --- registration -------------------------------------------------------------

    def register(
        self, principal_id: str, project_id: str, *, workspace_id: str, project_root: str
    ) -> Registration:
        """Register (or refresh) a project root after validating its registry and ownership."""
        if not contract.safe_relative_path(project_root):
            raise RegistrationRefusedError("invalid_root")
        with self._sessions() as session:
            if not session.owns_project(principal_id, project_id):
                raise RegistrationRefusedError("not_found")
        try:
            store = self._stores(workspace_id)
        except LookupError:
            raise RegistrationRefusedError("workspace_unavailable") from None
        path = f"{project_root}/registry.json"
        try:
            entry, data = self._read(store, path, MAX_POINTER_BYTES * 16)
            registry = contract.registry(data)
        except _UnitFailureError as failure:
            raise RegistrationRefusedError(failure.code) from None
        except ContractError as error:
            raise RegistrationRefusedError(error.code.value) from None
        if registry.my_pa_project_id != project_id:
            raise RegistrationRefusedError("registry_project_mismatch")
        if registry.workspace_id != workspace_id or registry.project_root != project_root:
            raise RegistrationRefusedError("registry_root_mismatch")
        registration = Registration(
            project_id=project_id,
            project_number=registry.project_number,
            folder_code=registry.folder_code,
            workspace_id=workspace_id,
            project_root=project_root,
            registry_revision=registry.registry_revision,
            registry_sha256=hashlib.sha256(data).hexdigest(),
            registry_version=entry.version,
        )
        with self._sessions() as session:
            session.register(principal_id, registration, KIND_ORDER, self._clock())
        return registration

    def set_enabled(
        self, principal_id: str, project_id: str, kind: PublicationKind, *, enabled: bool
    ) -> None:
        """Switch one kind; enabling re-verifies ownership (a miss is `not_found`)."""
        with self._sessions() as session:
            if session.registration(principal_id, project_id) is None:
                raise RegistrationRefusedError("not_found")
            if enabled and not session.owns_project(principal_id, project_id):
                raise RegistrationRefusedError("not_found")
            session.set_enabled(principal_id, project_id, kind, enabled, self._clock())

    def retry(self, principal_id: str, project_id: str, kind: PublicationKind) -> None:
        """Operator retry: clear the backoff so the next pass attempts at once."""
        with self._sessions() as session:
            if not session.clear_retry(principal_id, project_id, kind, self._clock()):
                raise RegistrationRefusedError("not_found")

    # --- the pass -----------------------------------------------------------------

    def run(self, principal_id: str) -> AdmissionReport:
        """One bounded pass over every enabled unit; never raises on a unit's failure."""
        counts: Counter[str] = Counter()
        units: list[tuple[Registration, PublicationKind, KindState]] = []
        with self._sessions() as session:
            for registration in session.registrations(principal_id):
                states = session.kind_states(principal_id, registration.project_id)
                # A project whose CONTENT head the native writer owns (WP-PDI-12) is
                # admitted only by that writer, right after its own readback.
                owned = session.content_writer_claimed(principal_id, registration.project_id)
                for kind in KIND_ORDER:
                    state = states.get(kind)
                    if kind is PublicationKind.CONTENT and owned:
                        counts["content_writer_owned"] += 1
                        continue
                    if state is not None and state.enabled:
                        units.append((registration, kind, state))
        for number, (registration, kind, state) in enumerate(units):
            if number >= self._settings.max_units:
                counts["units_deferred"] += 1
                continue
            counts["units"] += 1
            try:
                outcome = self._unit(principal_id, registration, kind, state)
            except Exception:  # one unit's failure never stops the pass
                outcome = "unit_failed"
                try:
                    self._fail_unit(
                        principal_id,
                        registration,
                        kind,
                        state,
                        _UnitFailureError("internal_error"),
                        None,
                        self._clock(),
                    )
                except Exception:  # the failure record itself failed: counted above
                    outcome = "unit_failed_unrecorded"
            counts[f"{kind.value}_{outcome}"] += 1
        return AdmissionReport(counts)

    def _unit(
        self,
        principal_id: str,
        registration: Registration,
        kind: PublicationKind,
        state: KindState,
    ) -> str:
        now = self._clock()
        try:
            store = self._stores(registration.workspace_id)
        except LookupError:
            return self._fail_unit(
                principal_id,
                registration,
                kind,
                state,
                _UnitFailureError("workspace_unavailable"),
                None,
                now,
            )
        unit = _Unit(principal_id, registration, kind, state, store, now)
        try:
            entry = store.stat(unit.pointer_path)
        except FilesRefusal as refusal:
            if refusal.reason in _UNSAFE_POINTER_REASONS:
                return self._fail_unit(
                    principal_id,
                    registration,
                    kind,
                    state,
                    _UnitFailureError("pointer_unsafe"),
                    None,
                    now,
                )
            pointer_state = (
                PointerState.NOT_PUBLISHED
                if refusal.reason is FilesReason.NOT_FOUND
                else PointerState.UNAVAILABLE
            )
            with self._sessions() as session:
                session.record_observation(
                    principal_id, unit.project_id, kind, state=pointer_state, now=now
                )
            return pointer_state.value
        except (FilesDomainError, FileWorkspaceUnavailableError):
            with self._sessions() as session:
                session.record_observation(
                    principal_id, unit.project_id, kind, state=PointerState.UNAVAILABLE, now=now
                )
            return PointerState.UNAVAILABLE.value
        try:
            return self._observed(unit, entry)
        except _UnitFailureError as failure:
            return self._fail_unit(principal_id, registration, kind, state, failure, entry, now)
        except Exception:  # recorded against this pointer version, so the backoff holds
            self._fail_unit(
                principal_id,
                registration,
                kind,
                state,
                _UnitFailureError("internal_error"),
                entry,
                now,
            )
            return "unit_failed"

    def _observed(self, unit: _Unit, entry: FileWorkspaceEntry) -> str:
        """A stat'd pointer: the no-read paths, the stability rule, then admission."""
        state = unit.state
        if entry.kind is not EntryKind.FILE or entry.size is None:
            raise _UnitFailureError("pointer_unsafe")
        if entry.size > MAX_POINTER_BYTES:
            raise _UnitFailureError("pointer_too_large")
        with self._sessions() as session:
            head = session.head(unit.principal, unit.project_id, unit.kind)
        active = None if head is None else head.active_publication_id
        if state.pointer_version == entry.version and state.failure_code is None:
            if (
                state.pointer_publication_id is not None
                and state.pointer_publication_id == active
                and state.pending_reason is None
            ):
                return "unchanged"
            if state.pending_reason == SUPERSEDED:
                return SUPERSEDED
        if (
            state.next_attempt_at is not None
            and unit.now < state.next_attempt_at
            and state.failure_pointer_version == entry.version
        ):
            return "retry_wait"
        if (state.pointer_size, state.pointer_version) != (entry.size, entry.version):
            with self._sessions() as session:
                session.record_observation(
                    unit.principal,
                    unit.project_id,
                    unit.kind,
                    state=PointerState.CHANGING,
                    now=unit.now,
                    version=entry.version,
                    size=entry.size,
                )
            return "skipped_unstable"
        return self._admit(unit, entry, active)

    def _fail_unit(
        self,
        principal_id: str,
        registration: Registration,
        kind: PublicationKind,
        state: KindState,
        failure: _UnitFailureError,
        entry: FileWorkspaceEntry | None,
        now: datetime,
    ) -> str:
        delay = min(
            self._settings.retry_base_seconds * 2 ** min(state.attempts, 16),
            self._settings.retry_max_seconds,
        )
        with self._sessions() as session:
            session.record_failure(
                principal_id,
                registration.project_id,
                kind,
                code=failure.code,
                publication_id=failure.publication_id,
                pointer_version=None if entry is None else entry.version,
                now=now,
                next_attempt_at=now + timedelta(seconds=delay),
            )
        return "failed"

    def admit_written(
        self,
        principal_id: str,
        project_id: str,
        *,
        pointer_version: str,
        policy: PromotionPolicy,
    ) -> str:
        """Admit a CONTENT pointer its single writer has just committed and read back.

        WP-PDI-12 (PDI-PLAT-23): the writer's own readback is the stability
        evidence, so only the two-poll rule is skipped; every other WP-PDI-2
        rule (registry, pointer, envelope, chain, objects, head CAS, the pointer
        recheck) applies unchanged and atomically. `policy` re-verifies the
        local binding and the writer's claim inside the activation transaction;
        a code refuses the promotion and nothing is admitted. The pointer must
        still be at `pointer_version`, else `pointer_moved`. The chain from the
        head to the pointer is admitted whole or not at all: a chain the pass
        budgets would admit only a prefix of is refused `chain_too_large`
        (the policy checks the state the whole chain makes current). Failures
        are recorded with backoff like a pass's; the outcome is returned.
        """
        now = self._clock()
        with self._sessions() as session:
            registration = session.registration(principal_id, project_id)
            states = {} if registration is None else session.kind_states(principal_id, project_id)
        state = states.get(PublicationKind.CONTENT)
        if registration is None or state is None or not state.enabled:
            raise RegistrationRefusedError("content_not_enabled")
        try:
            store = self._stores(registration.workspace_id)
        except LookupError:
            raise RegistrationRefusedError("workspace_unavailable") from None
        unit = _Unit(principal_id, registration, PublicationKind.CONTENT, state, store, now)
        entry: FileWorkspaceEntry | None = None
        try:
            try:
                entry = store.stat(unit.pointer_path)
            except (FilesRefusal, FilesDomainError, FileWorkspaceUnavailableError):
                raise _UnitFailureError("pointer_unavailable") from None
            if entry.version != pointer_version:
                return "pointer_moved"
            if entry.kind is not EntryKind.FILE or entry.size is None:
                raise _UnitFailureError("pointer_unsafe")
            if entry.size > MAX_POINTER_BYTES:
                raise _UnitFailureError("pointer_too_large")
            with self._sessions() as session:
                head = session.head(principal_id, project_id, PublicationKind.CONTENT)
            active = None if head is None else head.active_publication_id
            return self._admit(unit, entry, active, policy=policy, whole=True)
        except _UnitFailureError as failure:
            return self._fail_unit(
                principal_id, registration, unit.kind, state, failure, entry, now
            )

    def _admit(
        self,
        unit: _Unit,
        entry: FileWorkspaceEntry,
        active: str | None,
        *,
        policy: PromotionPolicy | None = None,
        whole: bool = False,
    ) -> str:
        registry, registry_bytes = self._registry(unit)
        _, pointer_bytes = self._read(
            unit.store, unit.pointer_path, MAX_POINTER_BYTES, entry, unit=unit
        )
        try:
            pointer = contract.pointer(pointer_bytes, unit.kind, registry)
        except ContractError as error:
            with self._sessions() as session:
                session.record_observation(
                    unit.principal,
                    unit.project_id,
                    unit.kind,
                    state=PointerState.INVALID,
                    now=unit.now,
                    version=entry.version,
                    size=entry.size,
                )
            raise _UnitFailureError(error.code.value) from None
        pointer_sha = hashlib.sha256(pointer_bytes).hexdigest()
        with self._sessions() as session:
            session.record_observation(
                unit.principal,
                unit.project_id,
                unit.kind,
                state=PointerState.OBSERVED,
                now=unit.now,
                version=entry.version,
                size=entry.size,
                sha256=pointer_sha,
                publication_id=pointer.publication_id,
            )
            existing = session.admission(
                unit.principal, unit.project_id, unit.kind, pointer.publication_id
            )
        if existing is not None and existing.envelope_sha256 != pointer.publication_sha256:
            raise _UnitFailureError("envelope_mismatch", pointer.publication_id)
        ref = PointerRef(
            path=unit.pointer_path,
            version=entry.version,
            sha256=pointer_sha,
            committed_utc=pointer.committed_utc,
            previous_publication_id=pointer.previous_publication_id,
        )
        if existing is not None and existing.publication_id == active:
            with self._sessions() as session:
                session.record_success(unit.principal, unit.project_id, unit.kind, unit.now)
            return "unchanged"
        generations: list[tuple[ValidatedGeneration, str | None]] = []
        plans: list[_ContentPlan] = []
        partial = False
        if existing is None:
            try:
                if unit.kind is PublicationKind.CONTENT:
                    plans, partial = self._content_plan(
                        unit, registry, registry_bytes, pointer, active
                    )
                    if partial and whole:
                        # The policy replays the whole chain; activating only a
                        # prefix of it would promote a state it never checked.
                        raise _UnitFailureError("chain_too_large")
                else:
                    generations = self._validate(unit, registry, registry_bytes, pointer)
            except _UnitFailureError as failure:
                raise _UnitFailureError(failure.code, pointer.publication_id) from None
        try:
            with self._sessions() as session:
                try:
                    stored = [
                        session.insert_admission(
                            unit.principal,
                            unit.project_id,
                            generation,
                            dependency_admission_id=dependency_id,
                            now=unit.now,
                        )
                        for generation, dependency_id in generations
                    ] + [self._store_content(unit, registry, session, plan) for plan in plans]
                except _UnitFailureError as failure:
                    raise _UnitFailureError(failure.code, pointer.publication_id) from None
                admission_id = existing.admission_id if existing is not None else stored[-1]
                bound = session

                def recheck() -> bool:
                    if policy is not None:
                        refused = policy(bound)
                        if refused is not None:
                            raise _UnitFailureError(refused, pointer.publication_id)
                    return self._unmoved(unit, entry)

                outcome = session.activate(
                    unit.principal,
                    unit.project_id,
                    unit.kind,
                    admission_id,
                    expected_previous=active,
                    pointer=ref,
                    recheck=recheck,
                    now=unit.now,
                    chain=tuple(stored) if unit.kind is PublicationKind.CONTENT else (),
                    partial=partial,
                )
                if outcome is ActivationOutcome.OLDER_THAN_ACTIVE:
                    # History only (PDI-PUB section 9): the generation stays stored
                    # `dependency_only`, no head moves, and the outcome is terminal
                    # for this pointer version -- no backoff, no re-validation.
                    session.record_success(unit.principal, unit.project_id, unit.kind, unit.now)
                    session.record_observation(
                        unit.principal,
                        unit.project_id,
                        unit.kind,
                        state=PointerState.OBSERVED,
                        now=unit.now,
                        version=entry.version,
                        size=entry.size,
                        sha256=pointer_sha,
                        publication_id=pointer.publication_id,
                        pending_reason=SUPERSEDED,
                    )
                    return SUPERSEDED
                if outcome not in (ActivationOutcome.ACTIVATED, ActivationOutcome.ALREADY_ACTIVE):
                    raise _RollbackError(outcome)
                session.record_success(unit.principal, unit.project_id, unit.kind, unit.now)
        except _RollbackError as rollback:
            if rollback.outcome is ActivationOutcome.POINTER_MOVED:
                with self._sessions() as session:
                    session.record_observation(
                        unit.principal,
                        unit.project_id,
                        unit.kind,
                        state=PointerState.CHANGING,
                        now=unit.now,
                        version=entry.version,
                        size=entry.size,
                        sha256=pointer_sha,
                        publication_id=pointer.publication_id,
                        pending_reason="pointer_advanced",
                    )
                return "pointer_moved"
            raise _UnitFailureError(rollback.outcome.value, pointer.publication_id) from None
        if not self._unmoved(unit, entry):
            with self._sessions() as session:
                session.record_observation(
                    unit.principal,
                    unit.project_id,
                    unit.kind,
                    state=PointerState.CHANGING,
                    now=unit.now,
                    version=entry.version,
                    size=entry.size,
                    sha256=pointer_sha,
                    publication_id=pointer.publication_id,
                    pending_reason="pointer_advanced",
                )
            return "admitted_pointer_advanced"
        if partial:
            return "advanced"  # the oldest prefix: the pointer is reached over later passes
        return "admitted" if outcome is ActivationOutcome.ACTIVATED else "unchanged"

    def _unmoved(self, unit: _Unit, entry: FileWorkspaceEntry) -> bool:
        try:
            again = unit.store.stat(unit.pointer_path)
        except (FilesDomainError, FileWorkspaceUnavailableError):
            return False
        return (again.size, again.version) == (entry.size, entry.version)

    # --- reading ------------------------------------------------------------------

    def _read(
        self,
        store: FileWorkspaceStore,
        path: str,
        limit: int,
        entry: FileWorkspaceEntry | None = None,
        *,
        unit: _Unit | None = None,
        expected_size: int | None = None,
    ) -> tuple[FileWorkspaceEntry, bytes]:
        """One whole file, bound to its observed version, size-bounded, streamed and hashed.

        `expected_size` (a referenced artifact's declared length) is checked on
        the stat, before a byte is read; `unit` charges the read to its budget.
        """
        try:
            observed = store.stat(path) if entry is None else entry
        except FilesRefusal as refusal:
            raise _UnitFailureError(
                "artifact_absent"
                if refusal.reason is FilesReason.NOT_FOUND
                else "artifact_unreadable"
            ) from None
        except (FilesDomainError, FileWorkspaceUnavailableError):
            raise _UnitFailureError("artifact_unreadable") from None
        if observed.kind is not EntryKind.FILE or observed.size is None:
            raise _UnitFailureError(ContractFailure.ARTIFACT_UNSAFE.value)
        if observed.size > limit:
            raise _UnitFailureError(ContractFailure.ARTIFACT_TOO_LARGE.value)
        if expected_size is not None and observed.size != expected_size:
            raise _UnitFailureError(ContractFailure.ARTIFACT_CORRUPT.value)
        if unit is not None:
            unit.charge(observed.size, self._settings.max_unit_bytes)
        chunks: list[bytes] = []
        reader = None
        try:
            reader = store.open_download(path, expected_version=observed.version)
            for chunk in reader.read_range(0, observed.size):
                chunks.append(chunk)
        except (FilesDomainError, FileWorkspaceUnavailableError):
            raise _UnitFailureError("artifact_changing") from None
        finally:
            if reader is not None:
                reader.close()
        data = b"".join(chunks)
        if len(data) != observed.size:
            raise _UnitFailureError("artifact_changing")
        return observed, data

    def _registry(self, unit: _Unit) -> tuple[Registry, bytes]:
        """The registered root registry, unchanged since registration (else `registry_changed`)."""
        _, data = self._read(
            unit.store, unit.registration.registry_path, MAX_POINTER_BYTES * 16, unit=unit
        )
        if hashlib.sha256(data).hexdigest() != unit.registration.registry_sha256:
            raise _UnitFailureError("registry_changed")
        with _contract():
            return contract.registry(data), data

    def _artifact(self, unit: _Unit, ref: contract.ArtifactRef) -> bytes:
        """One referenced payload: present, a regular file, exact length and digest."""
        _, data = self._read(
            unit.store,
            unit.path(ref.path),
            self._settings.max_artifact_bytes,
            unit=unit,
            expected_size=ref.bytes,
        )
        if len(data) != ref.bytes or hashlib.sha256(data).hexdigest() != ref.sha256:
            raise _UnitFailureError(ContractFailure.ARTIFACT_CORRUPT.value)
        return data

    def _envelope(
        self,
        unit: _Unit,
        kind: PublicationKind,
        registry: Registry,
        registry_bytes: bytes,
        publication_id: str,
        expected_sha256: str | None,
    ) -> tuple[contract.Envelope, str, bytes]:
        prefix = contract.publication_prefix(kind, publication_id)
        path = f"{prefix}/publication.json"
        _, data = self._read(unit.store, unit.path(path), MAX_POINTER_BYTES * 16, unit=unit)
        digest = hashlib.sha256(data).hexdigest()
        if expected_sha256 is not None and digest != expected_sha256:
            raise _UnitFailureError("envelope_mismatch")
        envelope = contract.envelope(
            data,
            kind,
            registry,
            hashlib.sha256(registry_bytes).hexdigest(),
            expected_publication_id=publication_id,
        )
        _, copy = self._read(
            unit.store, unit.path(f"{prefix}/registry.json"), MAX_POINTER_BYTES * 16, unit=unit
        )
        if copy != registry_bytes:
            raise _UnitFailureError(ContractFailure.REGISTRY_MISMATCH.value)
        return envelope, path, data

    # --- validation ---------------------------------------------------------------

    def _validate(
        self,
        unit: _Unit,
        registry: Registry,
        registry_bytes: bytes,
        pointer: contract.Pointer,
    ) -> list[tuple[ValidatedGeneration, str | None]]:
        """The INDEX or ENRICHMENT generation to store, with its dependency admission."""
        with _contract():
            envelope, path, data = self._envelope(
                unit,
                unit.kind,
                registry,
                registry_bytes,
                pointer.publication_id,
                pointer.publication_sha256,
            )
            if unit.kind is PublicationKind.INDEX:
                return [(self._index(unit, registry, envelope, path, data), None)]
        return [self._enrichment(unit, registry, registry_bytes, envelope, path, data)]

    def _index(
        self,
        unit: _Unit,
        registry: Registry,
        envelope: contract.Envelope,
        path: str,
        data: bytes,
    ) -> ValidatedGeneration:
        payloads = {ref.name: self._artifact(unit, ref) for ref in envelope.artifacts}
        manifest_bytes = payloads["manifest.json"]
        manifest = contract.load_json(manifest_bytes, failure=ContractFailure.MANIFEST_MISMATCH)
        if not (
            isinstance(manifest, dict)
            and manifest.get("schema_version") == 2
            and manifest.get("project") == registry.project_number
            and isinstance(manifest.get("libraries"), dict)
            and set(manifest["libraries"]) == {lib.prefix for lib in registry.libraries.values()}
            and envelope.source_manifest_sha256 == contract.sha256_hex(manifest_bytes)
        ):
            raise _UnitFailureError(ContractFailure.MANIFEST_MISMATCH.value)
        rows: list[contract.IndexRow] = []
        per_library: dict[str, dict[str, int]] = {}
        totals: Counter[str] = Counter()
        for side, scope in sorted(registry.libraries.items()):
            raw = payloads[scope.tsv_filename]
            inventory = contract.index_rows(
                raw, scope, registry.project_number, manifest["libraries"][scope.prefix]
            )
            declared = envelope.libraries[side]
            if declared["item_index_sha256"] != contract.sha256_hex(raw):
                raise _UnitFailureError(ContractFailure.MANIFEST_MISMATCH.value)
            if dict(inventory.counts) != declared["counts"]:
                raise _UnitFailureError(ContractFailure.COUNT_MISMATCH.value)
            artifact = envelope.artifact(scope.tsv_filename)
            if artifact is None or artifact.rows != inventory.counts["items"]:
                raise _UnitFailureError(ContractFailure.COUNT_MISMATCH.value)
            rows.extend(inventory.rows)
            per_library[side] = dict(inventory.counts)
            totals.update(inventory.counts)
        unmapped = 0
        drives = frozenset(scope.drive_id for scope in registry.libraries.values())
        for name in ("changes-latest.json", "changes-history.jsonl"):
            if name not in payloads:
                continue
            count = contract.validate_change_artifact(name, payloads[name])
            artifact = envelope.artifact(name)
            if artifact is None or artifact.rows != count:  # a `null` count is no count
                raise _UnitFailureError(ContractFailure.COUNT_MISMATCH.value)
            if name == "changes-latest.json":
                latest = contract.load_json(payloads[name])
                if not isinstance(latest, dict):
                    raise _UnitFailureError(ContractFailure.ARTIFACT_MALFORMED.value)
                for event in [*latest["file_changes"], *latest["folder_changes"]]:
                    if not isinstance(event, dict) or map_change_event(event, drives) is None:
                        unmapped += 1
        return ValidatedGeneration(
            kind=PublicationKind.INDEX,
            envelope=envelope,
            envelope_path=path,
            envelope_sha256=contract.sha256_hex(data),
            envelope_bytes=len(data),
            counts={"libraries": per_library, "change_events_unmapped": unmapped},
            index_rows=tuple(rows),
            totals=dict(totals),
        )

    def _dependency(
        self, unit: _Unit, registry: Registry, registry_bytes: bytes, publication_id: str
    ) -> AdmissionRecord:
        """The exact INDEX an ENRICHMENT names; admitted `dependency_only` when absent."""
        with self._sessions() as session:
            found = session.admission(
                unit.principal, unit.project_id, PublicationKind.INDEX, publication_id
            )
        if found is not None:
            return found
        with _contract("dependency_"):
            envelope, path, data = self._envelope(
                unit, PublicationKind.INDEX, registry, registry_bytes, publication_id, None
            )
            generation = self._index(unit, registry, envelope, path, data)
        with self._sessions() as session:
            found = session.admission(
                unit.principal, unit.project_id, PublicationKind.INDEX, publication_id
            )
            if found is None:
                admission_id = session.insert_admission(
                    unit.principal,
                    unit.project_id,
                    generation,
                    dependency_admission_id=None,
                    now=unit.now,
                )
                found = session.admission_by_id(unit.principal, unit.project_id, admission_id)
        if found is None:
            raise _UnitFailureError("dependency_absent")
        return found

    def _enrichment(
        self,
        unit: _Unit,
        registry: Registry,
        registry_bytes: bytes,
        envelope: contract.Envelope,
        path: str,
        data: bytes,
    ) -> tuple[ValidatedGeneration, str]:
        with _contract():
            payloads = {ref.name: self._artifact(unit, ref) for ref in envelope.artifacts}
            parsed = {
                side: contract.enrichment_rows(payloads[scope.enrichment_filename], scope)
                for side, scope in registry.libraries.items()
            }
        dependency = self._dependency(unit, registry, registry_bytes, envelope.dependencies[0])
        with self._sessions() as session:
            live = session.live_files(unit.principal, unit.project_id, dependency.admission_id)
        with _contract():
            if envelope.source_manifest_sha256 != dependency.source_manifest_sha256:
                raise ContractError(ContractFailure.DEPENDENCY_INVALID)
            rows: list[contract.EnrichmentRow] = []
            joins: list[contract.EnrichmentCategory] = []
            per_library: dict[str, dict[str, int]] = {}
            totals: Counter[str] = Counter()
            for side, scope in sorted(registry.libraries.items()):
                declared = envelope.libraries[side]
                index_digest = dependency.libraries.get(side, {}).get("item_index_sha256")
                if declared["item_index_sha256"] != index_digest:
                    raise ContractError(ContractFailure.DEPENDENCY_INVALID)
                library_rows = parsed[side]
                categories, counts = contract.enrichment_counts(
                    library_rows, live.get(scope.drive_id, {})
                )
                if counts != declared["counts"]:
                    raise ContractError(ContractFailure.COUNT_MISMATCH)
                artifact = envelope.artifact(scope.enrichment_filename)
                if artifact is None or artifact.rows != len(library_rows):
                    raise ContractError(ContractFailure.COUNT_MISMATCH)
                rows.extend(library_rows)
                joins.extend(categories)
                per_library[side] = counts
                totals.update({"rows": len(library_rows)})
            if "enrichment-manifest.json" in payloads:
                self._producer_manifest(
                    payloads["enrichment-manifest.json"], registry, envelope, parsed, dependency
                )
        return (
            ValidatedGeneration(
                kind=PublicationKind.ENRICHMENT,
                envelope=envelope,
                envelope_path=path,
                envelope_sha256=contract.sha256_hex(data),
                envelope_bytes=len(data),
                counts={"libraries": per_library},
                enrichment_rows=tuple(rows),
                dependency_joins=tuple(joins),
                totals=dict(totals),
            ),
            dependency.admission_id,
        )

    @staticmethod
    def _producer_manifest(
        data: bytes,
        registry: Registry,
        envelope: contract.Envelope,
        parsed: Mapping[str, Sequence[contract.EnrichmentRow]],
        dependency: AdmissionRecord,
    ) -> None:
        """An authentic producer enrichment manifest, as the reference builder checks it."""
        manifest: Any = contract.load_json(data, failure=ContractFailure.ARTIFACT_MALFORMED)
        ok = (
            isinstance(manifest, dict)
            and manifest.get("contract") == "pcc-enrichment-manifest-v1"
            and manifest.get("project") == registry.project_number
            and manifest.get("source_manifest_sha256") == dependency.source_manifest_sha256
            and isinstance(manifest.get("libraries"), dict)
            and set(manifest["libraries"]) == set(registry.libraries)
        )
        if ok:
            for side, scope in registry.libraries.items():
                entry = manifest["libraries"][side]
                artifact = envelope.artifact(scope.enrichment_filename)
                ok = ok and (
                    isinstance(entry, dict)
                    and artifact is not None
                    and entry.get("filename") == scope.enrichment_filename
                    and entry.get("sha256") == artifact.sha256
                    and entry.get("rows") == len(parsed[side])
                    and entry.get("item_index_sha256")
                    == dependency.libraries.get(side, {}).get("item_index_sha256")
                )
        if not ok:
            raise ContractError(ContractFailure.ARTIFACT_MALFORMED)

    # --- CONTENT (WP-PDI-2) -------------------------------------------------------

    def _content_plan(
        self,
        unit: _Unit,
        registry: Registry,
        registry_bytes: bytes,
        pointer: contract.Pointer,
        active: str | None,
    ) -> tuple[list[_ContentPlan], bool]:
        """The oldest pending prefix this pass admits, and whether it stops short.

        Walks predecessors from the pointer's generation back to the active head
        (`content.resolve_chain`; only envelopes are read and only predecessor
        ids kept), then plans at most `generations_per_pass` generations from the
        head forward, each with its capture INDEX (admitted `dependency_only` when
        absent), stopping before the generation whose declared bytes would pass
        the unit byte budget. A first generation over budget alone is refused
        (`publication_too_large`), recorded against this pointer version with the
        usual backoff. Each planned generation, once applied, is a valid head.
        """
        limits = self._settings.content
        budget = self._settings.max_unit_bytes
        with _contract():
            target = self._envelope(
                unit,
                PublicationKind.CONTENT,
                registry,
                registry_bytes,
                pointer.publication_id,
                pointer.publication_sha256,
            )
            if pointer.previous_publication_id != _content_predecessor(target[0]):
                raise ContractError(ContractFailure.POINTER_PREDECESSOR_MISMATCH)
        links: dict[str, str | None] = {target[0].publication_id: _content_predecessor(target[0])}

        def predecessor_of(publication: str) -> str | None:
            if publication not in links:
                try:
                    with _contract("dependency_"):
                        envelope, _, _ = self._envelope(
                            unit,
                            PublicationKind.CONTENT,
                            registry,
                            registry_bytes,
                            publication,
                            None,
                        )
                except _UnitFailureError as failure:
                    # A predecessor that is not there is a gap in the chain.
                    gap = failure.code == "dependency_artifact_absent"
                    raise _UnitFailureError("chain_gap" if gap else failure.code) from None
                links[publication] = _content_predecessor(envelope)
            return links[publication]

        def admitted(publication: str) -> bool:
            with self._sessions() as session:
                found = session.admission(
                    unit.principal, unit.project_id, PublicationKind.CONTENT, publication
                )
            return found is not None

        with _contract():
            order = content.resolve_chain(
                target[0].publication_id,
                predecessor_of,
                head=active,
                admitted=admitted,
                max_depth=limits.max_chain_depth,
            )
        plans: list[_ContentPlan] = []
        planned = 0  # declared artifact bytes of the generations planned so far
        for publication in order[: limits.generations_per_pass]:
            try:
                with _contract():
                    envelope, path, data = (
                        target
                        if publication == target[0].publication_id
                        else self._envelope(
                            unit,
                            PublicationKind.CONTENT,
                            registry,
                            registry_bytes,
                            publication,
                            None,
                        )
                    )
                cost = planned + sum(ref.bytes for ref in envelope.artifacts)
                if unit.spent[0] + cost > budget:
                    raise _UnitFailureError("publication_too_large")
                index_publication = next(d for d in envelope.dependencies if d.startswith("idx_"))
                dependency = self._dependency(unit, registry, registry_bytes, index_publication)
                if unit.spent[0] + cost > budget:
                    raise _UnitFailureError("publication_too_large")
            except _UnitFailureError as failure:
                if plans and failure.code.endswith("publication_too_large"):
                    break  # the rest waits for the next pass
                raise
            with _contract():
                for side, declared in envelope.libraries.items():
                    digest = declared["item_index_sha256"]
                    if digest is not None and digest != dependency.libraries.get(side, {}).get(
                        "item_index_sha256"
                    ):
                        raise ContractError(ContractFailure.DEPENDENCY_INVALID)
                if (
                    envelope.source_manifest_sha256 is not None
                    and envelope.source_manifest_sha256 != dependency.source_manifest_sha256
                ):
                    raise ContractError(ContractFailure.DEPENDENCY_INVALID)
            plans.append(_ContentPlan(envelope, path, data, dependency, index_publication))
            planned = cost
        return plans, len(plans) < len(order)

    def _store_content(
        self, unit: _Unit, registry: Registry, session: ProjectDocumentStore, plan: _ContentPlan
    ) -> str:
        """Validate and store one generation, one object at a time; its admission id.

        Runs inside the pass's single transaction: memory holds one object's
        passages and the generation's delta rows, never a generation's objects
        together. Later generations see earlier ones' objects as stored.
        """
        limits = self._settings.content
        failure = ContractFailure
        envelope, dependency = plan.envelope, plan.dependency
        with _contract():
            delta_ref = envelope.artifact(contract.CONTENT_DELTA)
            if delta_ref is None:  # the allowlist requires it; never reached
                raise ContractError(failure.ARTIFACT_MISSING_REQUIRED)
            rows = content.delta_rows(self._artifact(unit, delta_ref), registry, limits)
            if delta_ref.rows != len(rows):
                raise ContractError(failure.COUNT_MISMATCH)
            per_library: dict[str, Counter[str]] = {}
            for row in rows:
                per_library.setdefault(row.library, Counter())[row.operation] += 1
            if set(per_library) - set(envelope.libraries):
                raise ContractError(failure.LIBRARY_SCOPE_MISMATCH)
            for side, declared in envelope.libraries.items():
                counts = declared["counts"]
                declared_rows = counts.get("rows") if isinstance(counts, dict) else None
                if declared_rows is not None and declared_rows != sum(
                    per_library.get(side, Counter()).values()
                ):
                    raise ContractError(failure.COUNT_MISMATCH)
            folders = _content_folders(envelope)
        admission_id = session.insert_admission(
            unit.principal,
            unit.project_id,
            ValidatedGeneration(
                kind=PublicationKind.CONTENT,
                envelope=envelope,
                envelope_path=plan.path,
                envelope_sha256=contract.sha256_hex(plan.data),
                envelope_bytes=len(plan.data),
                counts={
                    "libraries": {
                        side: {
                            "rows": sum(counter.values()),
                            "upserts": counter["upsert"],
                            "invalidations": counter["invalidate"],
                        }
                        for side, counter in sorted(per_library.items())
                    },
                    "objects": len(folders),
                },
                totals={"rows": len(rows), "items": len(folders)},
            ),
            dependency_admission_id=dependency.admission_id,
            now=unit.now,
        )
        new: dict[str, KnownObject] = {}
        source_hashes: dict[ObjectIdentity, str] = {}
        for directory, files in sorted(folders.items()):
            with _contract():
                found = self._content_object(unit, registry, directory, files, plan.index)
                meta = found.metadata
                stored = session.content_objects(
                    unit.principal, unit.project_id, [meta.version_key]
                ).get(meta.version_key)
                # A re-published stored object must be that object, byte for byte.
                if stored is not None and stored.metadata_sha256 != found.metadata_sha256:
                    raise ContractError(failure.OBJECT_MISMATCH)
                identity = meta.identity
                if not session.observed_files(
                    unit.principal, unit.project_id, dependency.admission_id, [identity]
                ):
                    raise ContractError(failure.SOURCE_VERSION_UNKNOWN)
                hashes = session.content_source_hashes(
                    unit.principal, unit.project_id, [identity]
                ).get(identity, set())
                if identity in source_hashes:
                    hashes = hashes | {source_hashes[identity]}
                if hashes - {meta.source_sha256}:
                    raise ContractError(failure.SOURCE_VERSION_CONFLICT)
            source_hashes[identity] = meta.source_sha256
            if stored is None:
                session.insert_content_object(
                    unit.principal,
                    unit.project_id,
                    admission_id,
                    dependency.admission_id,
                    found,
                    unit.now,
                )
            new[meta.version_key] = KnownObject(
                version_key=meta.version_key,
                metadata_path=found.metadata_path,
                metadata_sha256=found.metadata_sha256,
                identity=identity,
                source_sha256=meta.source_sha256,
            )
        with _contract():
            named = {
                parsed[2]
                for row in rows
                if row.metadata_path is not None
                and (parsed := contract.content_object_name(row.metadata_path[8:])) is not None
            }
            known = {
                **session.content_objects(unit.principal, unit.project_id, named - set(new)),
                **new,
            }
            version_keys: list[str | None] = []
            upserted: set[str] = set()
            for row in rows:
                if row.metadata_path is None:
                    version_keys.append(None)
                    continue
                parsed = contract.content_object_name(row.metadata_path[8:])
                if parsed is None:  # `delta_rows` checked the shape; never reached
                    raise ContractError(failure.DELTA_INVALID)
                other = known.get(parsed[2])
                if other is None:
                    raise ContractError(failure.OBJECT_UNKNOWN)
                bound = (other.metadata_path, other.metadata_sha256, other.identity)
                if bound != (row.metadata_path, row.metadata_sha256, row.identity):
                    raise ContractError(failure.OBJECT_MISMATCH)
                if row.operation == "upsert":
                    upserted.add(other.version_key)
                version_keys.append(other.version_key)
            if set(new) - upserted:
                raise ContractError(failure.ARTIFACT_UNREFERENCED)
        session.insert_content_deltas(
            unit.principal, unit.project_id, admission_id, rows, version_keys
        )
        return admission_id

    def _content_object(
        self,
        unit: _Unit,
        registry: Registry,
        directory: str,
        files: Mapping[str, contract.ArtifactRef],
        index_publication: str,
    ) -> ContentObject:
        """One object folder, read and validated (bounded decompression, exact digests)."""
        limits = self._settings.content
        failure = ContractFailure
        metadata_ref = files.get(content.METADATA)
        if metadata_ref is None:
            raise ContractError(failure.ARTIFACT_MISSING_REQUIRED)
        if metadata_ref.bytes > contract.MAX_JSON_BYTES:
            raise ContractError(failure.ARTIFACT_TOO_LARGE)
        meta = content.metadata(self._artifact(unit, metadata_ref), registry, directory=directory)
        if set(files) != {content.METADATA} | {a.name for a in meta.artifacts}:
            raise ContractError(failure.OBJECT_MISMATCH)
        for artifact in meta.artifacts:
            ref = files[artifact.name]
            if (ref.bytes, ref.sha256) != (artifact.bytes, artifact.sha256):
                raise ContractError(failure.OBJECT_MISMATCH)
        passages_ref = files[content.PASSAGES]
        found = content.passages(self._artifact(unit, passages_ref), meta, limits)
        declared = meta.artifact(content.PASSAGES)
        if any(
            rows is not None and rows != len(found)
            for rows in (passages_ref.rows, None if declared is None else declared.rows)
        ):
            raise ContractError(failure.COUNT_MISMATCH)
        labelled = None
        labelled_sha = None
        classification_ref = files.get(content.CLASSIFICATION)
        if classification_ref is not None:
            if classification_ref.bytes > contract.MAX_JSON_BYTES * 16:
                raise ContractError(failure.ARTIFACT_TOO_LARGE)
            labelled = content.classification(self._artifact(unit, classification_ref), meta, found)
            labelled_sha = classification_ref.sha256
        return ContentObject(
            metadata=meta,
            metadata_path=metadata_ref.path,
            metadata_sha256=metadata_ref.sha256,
            metadata_bytes=metadata_ref.bytes,
            passages=found,
            classification=labelled,
            classification_sha256=labelled_sha,
            capture_index_publication_id=index_publication,
        )

    # --- CONTENT reads and operator actions (internal; WP-PDI-3 exposes the reads) ----

    def withhold(
        self, principal_id: str, project_id: str, drive_id: str, item_id: str, presence: str
    ) -> None:
        """Withhold one item (`access_revoked` / `out_of_scope`): sticky, current and history."""
        if presence not in WITHHOLD_STATES:
            raise RegistrationRefusedError("invalid_presence")
        with self._sessions() as session:
            if session.registration(principal_id, project_id) is None:
                raise RegistrationRefusedError("not_found")
            if not session.withhold(
                principal_id, project_id, drive_id, item_id, presence, self._clock()
            ):
                raise RegistrationRefusedError("not_found")

    def current_passages(
        self,
        principal_id: str,
        project_id: str,
        *,
        drive_id: str | None = None,
        item_id: str | None = None,
        selected_only: bool = True,
        limit: int = 100,
    ) -> list[PassageEvidence]:
        """Current captured passages (`source_passage_as_captured`), query-guarded."""
        with self._sessions() as session:
            if session.registration(principal_id, project_id) is None:
                raise RegistrationRefusedError("not_found")
            return session.current_passages(
                principal_id,
                project_id,
                drive_id=drive_id,
                item_id=item_id,
                selected_only=selected_only,
                limit=max(1, min(limit, 1000)),
            )

    def historical_passages(
        self, principal_id: str, project_id: str, version_key: str, *, limit: int = 100
    ) -> list[PassageEvidence]:
        """One object's passages by explicit request, labelled `historical`."""
        with self._sessions() as session:
            if session.registration(principal_id, project_id) is None:
                raise RegistrationRefusedError("not_found")
            return session.historical_passages(
                principal_id, project_id, version_key, limit=max(1, min(limit, 1000))
            )

    def checkpoint(self, principal_id: str, project_id: str) -> tuple[str | None, bool]:
        """Write a native CONTENT checkpoint at the head now (operator / maintenance).

        `(head, written)`: `(None, False)` without a CONTENT head; `written` is
        `False` when a checkpoint already exists at the head (idempotent).
        """
        with self._sessions() as session:
            if session.registration(principal_id, project_id) is None:
                raise RegistrationRefusedError("not_found")
            return session.checkpoint(principal_id, project_id, self._clock())

    def rebuild_content(
        self, principal_id: str, project_id: str, *, from_checkpoint: bool = True
    ) -> int:
        """Recovery: replay the stored chain into the states and rebuild current content."""
        with self._sessions() as session:
            if session.registration(principal_id, project_id) is None:
                raise RegistrationRefusedError("not_found")
            return session.rebuild_content(
                principal_id, project_id, from_checkpoint=from_checkpoint, now=self._clock()
            )

    def retention(
        self, principal_id: str, project_id: str, *, policy: str = PRESERVE
    ) -> RetentionPlan:
        """WP-PDI-7 (PDI-PLAT-18): the retention dry run; reads only, deletes nothing.

        `RetentionRefusedError(policy_not_approved)` for any policy but `preserve`;
        `RegistrationRefusedError("not_found")` without a registration. The policy
        is checked before anything is read. PDI semantic chunks live in the shared
        embedding chunk store (source kind `project_document_passage`): they are
        derived, rebuildable and counted by the semantic `status`, not here.
        """
        if policy != PRESERVE:
            raise RetentionRefusedError(POLICY_NOT_APPROVED)
        with self._sessions() as session:
            if session.registration(principal_id, project_id) is None:
                raise RegistrationRefusedError("not_found")
            retained, by_state = session.retention_counts(principal_id, project_id)
            content = session.content_status(principal_id, project_id)
        return plan_retention(
            policy=policy,
            retained=retained,
            admissions=by_state,
            chain_depth=None if content.head_publication_id is None else content.chain_depth,
            checkpoint_depth=content.checkpoint_depth,
            stale_objects=content.stale_objects,
            invalidated_objects=content.objects_invalidated,
        )

    # --- status -------------------------------------------------------------------

    def status(self, principal_id: str, project_id: str) -> ProjectStatus:
        """Per kind: pointer, heads, readiness, attempts; and both coverage joins."""
        with self._sessions() as session:
            return project_status(session, principal_id, project_id)


class StatusSource(Protocol):
    """The catalog reads `project_status` needs (WP-PDI-3 reuses it through the reads port)."""

    def registration(self, principal_id: str, project_id: str) -> Registration | None: ...

    def kind_states(
        self, principal_id: str, project_id: str
    ) -> dict[PublicationKind, KindState]: ...

    def head(self, principal_id: str, project_id: str, kind: PublicationKind) -> Head | None: ...

    def admission_by_id(
        self, principal_id: str, project_id: str, admission_id: str
    ) -> AdmissionRecord | None: ...

    def coverage(
        self,
        principal_id: str,
        project_id: str,
        *,
        index_id: str,
        enrichment_id: str,
        current_join: bool,
    ) -> CoverageCounts: ...

    def current_count(self, principal_id: str, project_id: str) -> int: ...

    def presence_counts(self, principal_id: str, project_id: str) -> dict[str, int]: ...

    def content_status(self, principal_id: str, project_id: str) -> ContentStatus: ...


def project_status(session: StatusSource, principal_id: str, project_id: str) -> ProjectStatus:
    """The internal status read (`ProjectDocumentAdmission.status`), on one open session.

    `RegistrationRefusedError("not_found")` when the Principal has no registration.
    """
    registration = session.registration(principal_id, project_id)
    if registration is None:
        raise RegistrationRefusedError("not_found")
    states = session.kind_states(principal_id, project_id)
    kinds: dict[PublicationKind, KindStatus] = {}
    active: dict[PublicationKind, AdmissionRecord | None] = {}
    for kind in KIND_ORDER:
        state = states.get(kind)
        if state is None:
            continue
        head = session.head(principal_id, project_id, kind)
        record = (
            None
            if head is None or head.active_admission_id is None
            else session.admission_by_id(principal_id, project_id, head.active_admission_id)
        )
        active[kind] = record
        dependency = (
            None
            if record is None or record.dependency_admission_id is None
            else session.admission_by_id(principal_id, project_id, record.dependency_admission_id)
        )
        kinds[kind] = KindStatus(
            kind=kind,
            enabled=state.enabled,
            readiness=_readiness(state, head),
            pointer_state=state.pointer_state,
            observed_publication_id=state.pointer_publication_id,
            observed_at=state.observed_at,
            pending_reason=state.pending_reason,
            active_publication_id=None if record is None else record.publication_id,
            active_admission_id=None if record is None else record.admission_id,
            activated_at=None if record is None else record.activated_at,
            dependency_publication_id=None if record is None else record.dependency_publication_id,
            dependency_state=None if dependency is None else dependency.state.value,
            attempts=state.attempts,
            last_attempt_at=state.last_attempt_at,
            last_success_at=state.last_success_at,
            last_failure_at=state.last_failure_at,
            failure_code=state.failure_code,
            next_attempt_at=state.next_attempt_at,
            counts={} if record is None else dict(record.counts),
            source_observed_utc=None if record is None else record.source_observed_utc,
            committed_utc=None if record is None else record.committed_utc,
            admitted_at=None if record is None else record.admitted_at,
        )
    enrichment = active.get(PublicationKind.ENRICHMENT)
    index = active.get(PublicationKind.INDEX)
    dependency_join = current_join = None
    if enrichment is not None and enrichment.dependency_admission_id is not None:
        dependency_join = session.coverage(
            principal_id,
            project_id,
            index_id=enrichment.dependency_admission_id,
            enrichment_id=enrichment.admission_id,
            current_join=False,
        )
        if index is not None:
            current_join = session.coverage(
                principal_id,
                project_id,
                index_id=index.admission_id,
                enrichment_id=enrichment.admission_id,
                current_join=True,
            )
    return ProjectStatus(
        project_id=project_id,
        registry_revision=registration.registry_revision,
        kinds=kinds,
        dependency_join=dependency_join,
        current_join=current_join,
        current_files=session.current_count(principal_id, project_id),
        presence=session.presence_counts(principal_id, project_id),
        content=(
            session.content_status(principal_id, project_id)
            if PublicationKind.CONTENT in states
            else None
        ),
    )

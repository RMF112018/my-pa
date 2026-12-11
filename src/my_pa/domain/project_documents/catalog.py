"""The values the admission service hands the catalog store, and what it reads back.

Kind-generic on purpose: a validated generation is a kind, its envelope
references, its counts and the parsed rows of that kind. A CONTENT generation
(WP-PDI-2) carries its `content` payload beside `index_rows` and
`enrichment_rows`: the validated delta rows, the objects it newly introduces and
its chain predecessor.

**State vocabulary** (PDI-PLAT-03, kept distinct):

* the producer's pointer as observed (`PointerState`): `unobserved`,
  `not_published` (no pointer: never a delete instruction), `observed`,
  `changing` (moved between two polls), `invalid`, `unavailable`;
* the native admission (`AdmissionState`): `active`, `historical` (was active,
  replaced by a newer head) and `dependency_only` (validated and stored only as
  the exact dependency of another generation; it never moved a head, presence or
  the projection). A failed attempt is not an admission: it is the kind state's
  durable failure code, attempts and next attempt time.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from my_pa.domain.project_documents.content import (
    Classification,
    ContentMetadata,
    DeltaRow,
    ObjectIdentity,
    Passage,
)
from my_pa.domain.project_documents.contract import (
    EnrichmentCategory,
    EnrichmentRow,
    Envelope,
    IndexRow,
    PublicationKind,
)

__all__ = [
    "ActivationOutcome",
    "AdmissionRecord",
    "AdmissionState",
    "ContentGeneration",
    "ContentObject",
    "ContentStatus",
    "CoverageCounts",
    "Head",
    "KindState",
    "KnownObject",
    "PassageEvidence",
    "PointerRef",
    "PointerState",
    "Registration",
    "ValidatedGeneration",
]


class PointerState(StrEnum):
    UNOBSERVED = "unobserved"
    NOT_PUBLISHED = "not_published"
    OBSERVED = "observed"
    CHANGING = "changing"
    INVALID = "invalid"
    UNAVAILABLE = "unavailable"


class AdmissionState(StrEnum):
    ACTIVE = "active"
    HISTORICAL = "historical"
    DEPENDENCY_ONLY = "dependency_only"


class ActivationOutcome(StrEnum):
    """What one promotion transaction did. Only `activated` changed the catalog."""

    ACTIVATED = "activated"
    ALREADY_ACTIVE = "already_active"
    HEAD_CONFLICT = "head_conflict"
    POINTER_MOVED = "pointer_moved"
    OLDER_THAN_ACTIVE = "older_than_active"


@dataclass(frozen=True, slots=True)
class Registration:
    """One (Principal, project) consumer registration; the Principal is the session's."""

    project_id: str
    project_number: str
    folder_code: str
    workspace_id: str
    project_root: str
    registry_revision: str
    registry_sha256: str
    registry_version: str

    @property
    def registry_path(self) -> str:
        return f"{self.project_root}/registry.json"


@dataclass(frozen=True, slots=True)
class KindState:
    """The durable per-kind switch and poll/retry state (never the catalog)."""

    kind: PublicationKind
    enabled: bool
    pointer_state: PointerState
    pointer_version: str | None = None
    pointer_size: int | None = None
    pointer_publication_id: str | None = None
    observed_at: datetime | None = None
    pending_reason: str | None = None
    attempts: int = 0
    last_attempt_at: datetime | None = None
    last_success_at: datetime | None = None
    last_failure_at: datetime | None = None
    failure_code: str | None = None
    failure_publication_id: str | None = None
    failure_pointer_version: str | None = None
    next_attempt_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class Head:
    active_admission_id: str | None
    active_publication_id: str | None
    activated_at: datetime | None


@dataclass(frozen=True, slots=True)
class AdmissionRecord:
    admission_id: str
    kind: PublicationKind
    publication_id: str
    state: AdmissionState
    envelope_sha256: str
    source_observed_utc: datetime
    dependency_publication_id: str | None
    dependency_admission_id: str | None
    pointer_version: str | None
    admitted_at: datetime
    activated_at: datetime | None
    counts: Mapping[str, object]
    libraries: Mapping[str, Mapping[str, object]]
    source_manifest_sha256: str | None


@dataclass(frozen=True, slots=True)
class PointerRef:
    """The exact pointer bytes a promotion was validated from."""

    path: str
    version: str
    sha256: str
    committed_utc: datetime
    #: The producer's declared predecessor (recorded, not trusted as a chain).
    previous_publication_id: str | None = None


@dataclass(frozen=True, slots=True)
class ContentObject:
    """One content object a CONTENT generation newly introduces, every byte validated."""

    metadata: ContentMetadata
    metadata_path: str
    metadata_sha256: str
    metadata_bytes: int
    passages: tuple[Passage, ...]
    classification: Classification | None
    classification_sha256: str | None
    #: The INDEX admission the generation was captured against (provenance FK).
    capture_index_publication_id: str

    @property
    def modalities(self) -> tuple[str, ...]:
        return tuple(sorted({passage.extraction_method for passage in self.passages}))


@dataclass(frozen=True, slots=True)
class KnownObject:
    """An object already stored (or introduced earlier in the same chain walk)."""

    version_key: str
    metadata_path: str
    metadata_sha256: str
    identity: ObjectIdentity
    source_sha256: str


@dataclass(frozen=True, slots=True)
class ContentGeneration:
    """The CONTENT payload of a validated generation."""

    #: The delta rows exactly as published, each with its resolved object (or None).
    rows: tuple[DeltaRow, ...]
    version_keys: tuple[str | None, ...]
    #: Objects this generation's artifacts introduce (existing ones are bound by digest).
    objects: tuple[ContentObject, ...]
    index_publication_id: str
    predecessor_publication_id: str | None


@dataclass(frozen=True, slots=True)
class PassageEvidence:
    """One passage served from the catalog, with its exact provenance and labels."""

    drive_id: str
    item_id: str
    library_side: str
    source_etag: str
    source_sha256: str
    version_key: str
    extraction_profile: str
    extractor_version: str
    object_coverage: str
    ordinal: int
    locator: str
    text: str
    extraction_method: str
    passage_coverage: str
    #: `source_passage_as_captured`, and `historical` for an explicit historical read.
    labels: tuple[str, ...]
    selected_variant: bool
    content_publication_id: str
    index_publication_id: str | None


@dataclass(frozen=True, slots=True)
class ContentStatus:
    """CONTENT head, chain, coverage and current-eligibility figures (WP-PDI-3 exposes it)."""

    head_publication_id: str | None
    chain_depth: int
    checkpoint_depth: int | None
    objects: int
    objects_valid: int
    objects_invalidated: int
    current_items: int
    current_variants: int
    current_passages: int
    #: Valid objects whose source version is not the active INDEX's (never current).
    stale_objects: int
    #: Selected current variants per coverage state.
    coverage: Mapping[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ValidatedGeneration:
    """One generation whose every byte was read, hashed and validated outside the database."""

    kind: PublicationKind
    envelope: Envelope
    envelope_path: str
    envelope_sha256: str
    envelope_bytes: int
    counts: Mapping[str, object]
    index_rows: tuple[IndexRow, ...] = ()
    enrichment_rows: tuple[EnrichmentRow, ...] = ()
    dependency_joins: tuple[EnrichmentCategory, ...] = ()
    totals: Mapping[str, int] = field(default_factory=dict)
    content: ContentGeneration | None = None


@dataclass(frozen=True, slots=True)
class CoverageCounts:
    """One join's category counts plus live files without any row."""

    categories: Mapping[str, int]
    live_files: int
    files_without_row: int

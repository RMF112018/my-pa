"""The values the admission service hands the catalog store, and what it reads back.

Kind-generic on purpose: a validated generation is a kind, its envelope
references, its counts and the parsed rows of that kind. WP-PDI-2 adds a CONTENT
payload beside `index_rows` and `enrichment_rows` without changing the shape of
the rest.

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
    "CoverageCounts",
    "Head",
    "KindState",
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


@dataclass(frozen=True, slots=True)
class CoverageCounts:
    """One join's category counts plus live files without any row."""

    categories: Mapping[str, int]
    live_files: int
    files_without_row: int

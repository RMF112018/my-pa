"""My PA's native document register, the pure half (WP-NIX-2).

Owner decision 2026-12-22: My PA keeps its own enrichment register over the
complete owner-defined NAS corpus, as database records, independent of the
producer's SharePoint ENRICHMENT files. The register is not a second writer:
each row is assembled at read time from the records the native passes already
keep for one observed file:

* the mirror observation (WP-PDI-9 / WP-NIX-1): root, exact workspace path,
  file token, size, SHA-256 and observation state;
* the newest extraction job of those bytes (WP-PDI-10): status, coverage,
  pages, OCR pages, characters, truncation and recorded gaps;
* the newest classification job of that extraction (WP-PDI-11): status,
  content basis, model stage, and its document type, CSI division and model
  summary values.

**WP-NIX-7: what the content says, 0..N.** A row serves every document type
and CSI code the content evidences, surest first, each with its confidence,
method and (for CSI) the loaded catalog's title, plus an explicit outcome per
field (`classification.Outcome`): `evidenced`, `none_found`,
`not_applicable` (a CV or a policy has no CSI code), `path_only` or
`no_content`. A path value is a hint, listed apart, never the answer
(`classification.ranked`). The codes a `not_applicable` gate holds back stay
stored and are served apart as `csi_withheld`, so a wrong gate can be seen.
The row also serves the document's outline (subject and header lines, extent,
named parts, members, headings) with each entry's locator; outline text is
source text and interaction capture omits it.
The single `doc_type` and `csi_division` keys stay, as the first served value,
for existing clients.

**Enrichment method** (`method_of`) is one closed value per row, kept apart so
a path or a guess is never counted as content:

* `content_model` -- staged content evidences a value and the local model
  answered for this exact version;
* `content_rules` -- staged content evidences a value, deterministic rules only
  (the model stage is off, pending, retrying or gave up);
* `content_unresolved` -- staged content, but nothing it evidences;
* `path_only` -- no staged content: path metadata only;
* `unsupported` -- no parser for the format, or a file the mirror will not read;
* `failed` -- extraction or classification gave up;
* `pending` -- not yet hashed, extracted or classified.

Only `content_model` and `content_rules` count as content coverage.

Nothing here reads a file, the database or a model.
"""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Final

from my_pa.domain.project_documents.classification import (
    ClassificationStatus,
    ClassifiedValue,
    ContentBasis,
    Evidence,
    Field,
    JobState,
    Label,
    Method,
    ModelState,
    csi_outcome,
    ranked,
    type_outcome,
    withheld,
)
from my_pa.domain.project_documents.enrichment_reads import StoredEnrichment
from my_pa.domain.project_documents.extraction import JobStatus
from my_pa.domain.project_documents.mirror_sync import LocalState

__all__ = [
    "CONTENT_METHODS",
    "DEFAULT_LIMIT",
    "MAX_LIMIT",
    "MAX_PREFIX_CHARS",
    "EnrichmentMethod",
    "NativeHit",
    "RegisterCursor",
    "RegisterRow",
    "counts_payload",
    "decode_cursor",
    "encode_cursor",
    "method_of",
    "value_of",
]

DEFAULT_LIMIT: Final = 50
MAX_LIMIT: Final = 200
MAX_PREFIX_CHARS: Final = 1024
MAX_SUMMARY_CHARS: Final = 2000


class EnrichmentMethod(StrEnum):
    """How one register row's current version was enriched (module docstring)."""

    CONTENT_MODEL = "content_model"
    CONTENT_RULES = "content_rules"
    CONTENT_UNRESOLVED = "content_unresolved"
    PATH_ONLY = "path_only"
    UNSUPPORTED = "unsupported"
    FAILED = "failed"
    PENDING = "pending"


#: The methods that count as content coverage.
CONTENT_METHODS: Final = frozenset({EnrichmentMethod.CONTENT_MODEL, EnrichmentMethod.CONTENT_RULES})

_EXTRACTION_PENDING: Final = frozenset(
    {JobStatus.ELIGIBLE, JobStatus.QUEUED, JobStatus.EXTRACTING, JobStatus.DEFERRED}
)


def method_of(
    *,
    observation_state: str,
    extraction_status: str | None,
    classification_state: str | None,
    classification_status: str | None,
    model_state: str | None,
) -> EnrichmentMethod:
    """The one closed enrichment method of a row (module docstring)."""
    state = LocalState(observation_state)
    if state is LocalState.UNSUPPORTED:
        return EnrichmentMethod.UNSUPPORTED
    if state is not LocalState.HASHED or extraction_status is None:
        return EnrichmentMethod.PENDING
    extraction = JobStatus(extraction_status)
    if extraction is JobStatus.UNSUPPORTED:
        return EnrichmentMethod.UNSUPPORTED
    if extraction is JobStatus.FAILED and classification_state is None:
        return EnrichmentMethod.FAILED
    if extraction in _EXTRACTION_PENDING and classification_state is None:
        return EnrichmentMethod.PENDING
    if classification_state is None:
        return EnrichmentMethod.PENDING
    job = JobState(classification_state)
    if job is JobState.FAILED:
        return EnrichmentMethod.FAILED
    if job is not JobState.CLASSIFIED or classification_status is None:
        return EnrichmentMethod.PENDING
    status = ClassificationStatus(classification_status)
    if status is ClassificationStatus.UNSUPPORTED:
        return EnrichmentMethod.UNSUPPORTED
    if status is ClassificationStatus.PATH_FALLBACK:
        return EnrichmentMethod.PATH_ONLY
    if status is ClassificationStatus.UNRESOLVED:
        return EnrichmentMethod.CONTENT_UNRESOLVED
    if model_state is not None and ModelState(model_state) is ModelState.DONE:
        return EnrichmentMethod.CONTENT_MODEL
    return EnrichmentMethod.CONTENT_RULES


@dataclass(frozen=True, slots=True)
class RegisterRow:
    """One observed file's register record (assembled, never stored)."""

    drive_id: str
    root_kind: str
    root_name: str
    workspace_id: str
    path: str
    size: int
    version: str
    sha256: str | None
    observation_state: str
    observation_reason: str | None
    extractor_id: str | None
    extraction_status: str | None
    extraction_reason: str | None
    coverage: str | None
    pages: int | None
    ocr_pages: int | None
    chars: int | None
    truncated: bool | None
    gaps: tuple[str, ...]
    classification_state: str | None
    classification_status: str | None
    model_state: str | None
    model_name: str | None
    #: WP-NIX-7: the classification's content basis, its served values (types,
    #: CSI codes, outline) in stored order, and the catalog title of each code.
    content_basis: str | None
    values: tuple[ClassifiedValue, ...]
    csi_titles: Mapping[str, str]
    summary: str | None
    observed_at: str | None
    #: EIX-2: the current enricher's job of the newest extraction (`None`: none
    #: stored), that extraction's key in the project (sha256, extractor id and
    #: version) and when the observed version was first seen.
    enrichment: StoredEnrichment | None = None
    enrichment_key: tuple[str, str, str] | None = None
    observed: datetime | None = None

    @property
    def method(self) -> EnrichmentMethod:
        return method_of(
            observation_state=self.observation_state,
            extraction_status=self.extraction_status,
            classification_state=self.classification_state,
            classification_status=self.classification_status,
            model_state=self.model_state,
        )

    def _basis(self) -> ContentBasis | None:
        if self.content_basis is None or self.classification_state != JobState.CLASSIFIED.value:
            return None
        return ContentBasis(self.content_basis)

    def _typed(self, basis: ContentBasis | None) -> dict[str, object]:
        if basis is None:
            return {"doc_types": [], "doc_type_outcome": None, "doc_type_path_hints": []}
        answer, hints = ranked(basis, self.values, Field.DOC_TYPE)
        return {
            "doc_types": [_judged(value) for value in answer],
            "doc_type_outcome": type_outcome(basis, self.values).value,
            "doc_type_path_hints": sorted({value.value for value in hints}),
        }

    def _csi(self, basis: ContentBasis | None) -> dict[str, object]:
        if basis is None:
            return {
                "csi_codes": [],
                "csi_outcome": None,
                "csi_withheld": [],
                "csi_path_hints": [],
            }
        answer, hints = ranked(basis, self.values, Field.CSI_DIVISION)
        return {
            "csi_codes": [
                {**_judged(value), "title": self.csi_titles.get(value.value)} for value in answer
            ],
            "csi_outcome": csi_outcome(basis, self.values).value,
            "csi_withheld": [
                {**_judged(value), "title": self.csi_titles.get(value.value)}
                for value in withheld(basis, self.values)
            ],
            "csi_path_hints": [
                {"code": code, "title": self.csi_titles.get(code)}
                for code in sorted({value.value for value in hints})
            ],
        }

    def _first(self, basis: ContentBasis | None, field_: Field) -> str | None:
        """The surest served value of a field (the single key existing clients read)."""
        if basis is None:
            return None
        answer, _hints = ranked(basis, self.values, field_)
        return answer[0].value if answer else None

    def _outline(self) -> list[dict[str, object]]:
        return [
            {
                "kind": value.qualifier,
                "text": value.value,
                "locator": next((ref.locator for ref in value.evidence if ref.locator), None),
            }
            for value in self.values
            if value.field is Field.OUTLINE
        ]

    def payload(self) -> dict[str, object]:
        """The served record: exact values, the summary labelled advisory model output."""
        method = self.method
        summary = self.summary[:MAX_SUMMARY_CHARS] if self.summary else None
        basis = self._basis()
        typed = self._typed(basis)
        csi = self._csi(basis)
        first_type = self._first(basis, Field.DOC_TYPE)
        first_code = self._first(basis, Field.CSI_DIVISION)
        return {
            "drive_id": self.drive_id,
            "root_kind": self.root_kind,
            "root_name": self.root_name,
            "workspace_id": self.workspace_id,
            "path": self.path,
            "size": self.size,
            "version": self.version,
            "sha256": self.sha256,
            "enrichment_method": method.value,
            "content_covered": method in CONTENT_METHODS,
            "observation": {"state": self.observation_state, "reason": self.observation_reason},
            "extraction": {
                "extractor_id": self.extractor_id,
                "status": self.extraction_status,
                "reason": self.extraction_reason,
                "coverage": self.coverage,
                "pages": self.pages,
                "ocr_pages": self.ocr_pages,
                "chars": self.chars,
                "truncated": self.truncated,
                "gaps": list(self.gaps),
            },
            "classification": {
                "state": self.classification_state,
                "status": self.classification_status,
                "model_state": self.model_state,
                "model_name": self.model_name,
                "content_basis": self.content_basis,
                "doc_type": first_type,
                "csi_division": first_code,
                **typed,
                **csi,
                "summary": summary,
                "summary_label": "advisory_model_summary" if summary else None,
            },
            "outline": self._outline(),
            "observed_at": self.observed_at,
        }


def _judged(value: ClassifiedValue) -> dict[str, object]:
    """One served type or CSI value: what, how sure, and how it was found."""
    return {
        "value": value.value,
        "confidence": value.confidence,
        "method": value.method.value,
        "uncertainty": value.uncertainty,
        "label": value.label.value,
    }


def value_of(raw: Mapping[str, object]) -> ClassifiedValue:
    """One stored classification value from its served JSON object (the register query)."""
    evidence_raw = raw.get("evidence")
    evidence = tuple(
        Evidence.from_json(item)
        for item in (evidence_raw if isinstance(evidence_raw, list) else [])
        if isinstance(item, Mapping)
    )

    def text(name: str) -> str | None:
        value = raw.get(name)
        return value if isinstance(value, str) else None

    confidence = raw.get("confidence")
    return ClassifiedValue(
        field=Field(str(raw["field"])),
        value=str(raw["value"]),
        method=Method(str(raw["method"])),
        confidence=float(confidence) if isinstance(confidence, int | float) else 0.0,
        label=Label(str(raw["label"])),
        uncertainty=str(raw.get("uncertainty") or "unknown"),
        evidence=evidence or (Evidence(locator="unknown"),),
        qualifier=text("qualifier"),
        rule_id=text("rule_id"),
        rule_version=text("rule_version"),
        prompt_version=text("prompt_version"),
        model=text("model_name"),
    )


@dataclass(frozen=True, slots=True)
class NativeHit:
    """One ranked staged passage of a current observed file."""

    drive_id: str
    root_name: str
    root_kind: str
    workspace_id: str
    path: str
    version: str
    sha256: str
    extractor_id: str
    ordinal: int
    locator: str
    excerpt: str
    rank: float


@dataclass(frozen=True, slots=True)
class RegisterCursor:
    """A keyset position: the last (drive, path) served under one request digest."""

    digest: str
    drive_id: str
    path: str


def encode_cursor(cursor: RegisterCursor) -> str:
    raw = json.dumps([cursor.digest, cursor.drive_id, cursor.path], separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(value: str) -> RegisterCursor | None:
    """The cursor, or None when it is not one this module wrote."""
    try:
        padded = value + "=" * (-len(value) % 4)
        parts = json.loads(base64.urlsafe_b64decode(padded.encode()).decode())
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None
    if not (isinstance(parts, list) and len(parts) == 3 and all(isinstance(p, str) for p in parts)):
        return None
    return RegisterCursor(digest=parts[0], drive_id=parts[1], path=parts[2])


def counts_payload(counts: Mapping[tuple[str, str], int]) -> dict[str, dict[str, int]]:
    """Per drive, every method's count (zero included) and the content total."""
    drives = sorted({drive for drive, _method in counts})
    out: dict[str, dict[str, int]] = {}
    for drive in drives:
        row = {method.value: counts.get((drive, method.value), 0) for method in EnrichmentMethod}
        row["content_covered"] = sum(row[m.value] for m in CONTENT_METHODS)
        row["total"] = sum(counts.get((drive, m.value), 0) for m in EnrichmentMethod)
        out[drive] = row
    return out

"""The native CONTENT producer, the pure half (WP-PDI-12, PDI-PLAT-23).

My PA is the primary producer of PDI-PUB v1.0.0 CONTENT from verified NAS
mirror versions. This module turns one *verified* source version and its
privately staged WP-PDI-10 extraction (plus, where the contract allows, its
WP-PDI-11 native classification) into the exact bytes of one immutable content
object, and a set of objects plus delta rows into one generation (delta,
envelope) and its `CONTENT/manifest.json` pointer. Nothing here reads a file,
the database or a clock; the application stages, commits and admits.

**Identity.** The object's `payload_sha256`, `version_key` and folder are the
consumer's own formulas (`consumer_interpretation`), so producer and consumer
cannot disagree; the generation id is the contract's `publication_id`. Every
built object and generation is re-validated here by the WP-PDI-2 validators
(`content.metadata`, `content.passages`, `content.classification`,
`content.delta_rows`, `contract.envelope`, `contract.pointer`) before it is
returned, so nothing invalid is ever staged.

**Bytes.** JSON documents are the contract's canonical JSON plus a final
newline. `passages.jsonl.gz` is a single-member gzip built by hand (`mtime` 0,
`XFL` 2, `OS` 255, raw deflate level 9, CRC-32 and length), so the same
passages give the same bytes on every host. Same input, same object: a retry
rebuilds byte-identical objects and an identical generation id.

**Only verified versions.** `build_object` refuses (`UnboundSourceError`) a
source whose mirror binding is not `verified` at exactly that eTag and those
bytes: an unbound or candidate local file is never emitted as canonical
CONTENT (PLAT-20/23). Its staged extraction stays private.

**Coverage is honest.** The object's coverage is the staged extraction's
(`complete_for_profile`, `partial`, ...), downgraded to `partial` with an
explicit gap when the extraction truncated anything; inspected and total units
and the extractor's gaps are carried as recorded. `source_verified_utc` is the
binding's verification time, never a live-source claim.

**Classification** (`classification_document`). The strict
`pdi-classification-v1` schema has three methods: `content_llm`,
`path_fallback`, `unresolved`. A native local-model document type with passage
evidence maps to `content_llm`; a native path-metadata document type maps to
`path_fallback` (no passage evidence, the mirror path is never written). A
lexical-rule-only classification has no faithful wire method, so no
`classification.json` is written for it: it stays native
(`project_document_classification_values`, keyed by the same SHA-256 and
extractor profile as the object). Roles and captured identifiers/observations
ride along only with passage evidence inside this object.

**Completeness** (`Completeness`, `more_complete`, WP-PDI-19). Extraction of
one unchanged source version is not deterministic under a pass deadline: the
same bytes can stage more or fewer passages, or the same passages with other
gaps. A rebuild therefore supersedes a valid object of the *same source
identity* (drive, item, eTag, source SHA-256 and extraction profile) only when
it is strictly more complete (`more_complete`); otherwise the valid object is
kept. A rebuild whose version key already exists (same payload) never cites
metadata other than the object's own: the stored or written metadata is
adopted (`adopt_metadata`), never re-stamped.

**Delta and replay.** `DeltaOp` is one row; `compact` removes rows whose effect
a later row in the same delta overrides (it never changes the fold result:
`fold(compact(ops)) == fold(ops)`, tested), and `fold` replays rows over a
valid-object map -- the writer's replay of its own committed-but-unadmitted
generations over the admitted state.
"""

from __future__ import annotations

import struct
import zlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Final

from my_pa.domain.project_documents import content, contract
from my_pa.domain.project_documents.consumer_interpretation import (
    content_object_dir,
    payload_sha256,
    version_key,
)
from my_pa.domain.project_documents.contract import (
    ContractError,
    PublicationKind,
    Registry,
    canonical_json,
    sha256_hex,
)
from my_pa.domain.project_documents.extraction import (
    PENDING,
    page_ranges,
    pending_gap_pages,
    pending_pages,
    placeholder_page,
)

__all__ = [
    "MAX_GAPS",
    "OBSERVATION_BASIS",
    "PRODUCER_NAME",
    "WRITER_VERSION",
    "BindingFact",
    "BuiltGeneration",
    "BuiltObject",
    "Candidate",
    "ClassificationValue",
    "Completeness",
    "DeltaOp",
    "GenerationRecord",
    "IndexDependency",
    "ItemRecord",
    "NativeObject",
    "SourceVersion",
    "StagedExtraction",
    "StagedText",
    "UnboundSourceError",
    "WriterState",
    "adopt_metadata",
    "binding_violation",
    "build_generation",
    "build_object",
    "classification_document",
    "compact",
    "deterministic_gzip",
    "deterministic_gzip_stream",
    "document_bytes",
    "fold",
    "format_utc",
    "more_complete",
    "object_coverage",
    "over_content_limits",
    "pointer_bytes",
    "strict_binding_violation",
]

#: The `producer.name` of every generation this writer publishes. Ownership of a
#: CONTENT head is decided on it: a pointer or head naming another producer is
#: never written over (`ownership_conflict`).
PRODUCER_NAME: Final = "my-pa-native-content"
#: The writer's version (`producer.version`); bump when the object bytes change.
WRITER_VERSION: Final = "pdi-content-writer-v1"
#: The envelope's `source.observation_basis`.
OBSERVATION_BASIS: Final = "native_verified_mirror_binding"
#: At most this many gaps are recorded (the consumer's bound is 1000).
MAX_GAPS: Final = 1000
#: The evidence refs one classification claim carries at most.
MAX_EVIDENCE: Final = 3
#: A quote is cut to this many characters (an exact prefix of the passage span).
MAX_QUOTE: Final = 300
_VERIFIED: Final = "verified"


class UnboundSourceError(ValueError):
    """The source version is not bound `verified` to these exact bytes (never published)."""


def format_utc(value: datetime) -> str:
    """An RFC 3339 UTC instant with `Z` (whole seconds: the contract's `date-time`)."""
    return value.astimezone(UTC).replace(microsecond=0, tzinfo=None).isoformat() + "Z"


def document_bytes(document: object) -> bytes:
    """One JSON document as written: canonical JSON and a final newline."""
    return canonical_json(document) + b"\n"


def deterministic_gzip(data: bytes) -> bytes:
    """A single-member gzip whose bytes depend on `data` only (module docstring)."""
    return deterministic_gzip_stream((data,), max_bytes=None)


def deterministic_gzip_stream(chunks: Iterable[bytes], *, max_bytes: int | None) -> bytes:
    """`deterministic_gzip` of the chunks joined, compressed as they come.

    WP-PDI-20e corrective 2: byte-identical to `deterministic_gzip(b"".join(chunks))`
    (deflate output does not depend on how its input is split), without the
    joined input ever being held. Past `max_bytes` of input it refuses
    (`content_too_large`) at once, before the rest is produced.
    """
    compressor = zlib.compressobj(9, zlib.DEFLATED, -15, 9)
    body: list[bytes] = []
    crc = 0
    size = 0
    for chunk in chunks:
        size += len(chunk)
        if max_bytes is not None and size > max_bytes:
            raise ContractError(contract.ContractFailure.CONTENT_TOO_LARGE)
        crc = zlib.crc32(chunk, crc)
        body.append(compressor.compress(chunk))
    body.append(compressor.flush())
    header = b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x02\xff"
    trailer = struct.pack("<II", crc & 0xFFFFFFFF, size & 0xFFFFFFFF)
    return header + b"".join(body) + trailer


# --- inputs ----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SourceVersion:
    """One exact source version and the binding that proves the local bytes are it."""

    library: str
    drive_id: str
    item_id: str
    source_etag: str
    #: SHA-256 of the stable local bytes the binding verified (the source bytes).
    source_sha256: str
    binding_status: str
    binding_etag: str
    binding_sha256: str | None
    verified_utc: datetime
    web_url: str | None


@dataclass(frozen=True, slots=True)
class StagedText:
    """One staged passage (WP-PDI-10), as read from the private staging table."""

    locator: str
    text: str
    extraction_method: str
    coverage: str
    truncated: bool


@dataclass(frozen=True, slots=True)
class StagedExtraction:
    """One staged extraction of the exact bytes under one extractor profile."""

    extractor_id: str
    #: The profile (`pdi-pdf-v1`): the contract's `extraction_profile`.
    profile: str
    #: The engine that staged the passages, recorded with them (`extractor_version`).
    engine_version: str | None
    coverage: str
    inspected_units: int | None
    total_units: int | None
    gaps: tuple[str, ...]
    truncated: bool
    passages: tuple[StagedText, ...]

    @property
    def extractor_version(self) -> str:
        """The contract's `extractor_version`: the staging engine, else the profile."""
        value = self.engine_version or self.profile
        return value[: content.MAX_SHORT]


@dataclass(frozen=True, slots=True)
class ClassificationValue:
    """One native classified value (WP-PDI-11) reduced to what the wire can carry."""

    field: str
    value: str
    method: str
    confidence: float
    label: str
    qualifier: str | None = None
    #: Passage evidence only: (locator, quote or None, start, end).
    refs: tuple[tuple[str, str | None, int | None, int | None], ...] = ()
    model: str | None = None
    prompt_version: str | None = None


# --- one object ------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BuiltObject:
    """One immutable content object: its files (logical file name -> bytes) and identity."""

    library: str
    drive_id: str
    item_id: str
    source_etag: str
    source_sha256: str
    extraction_profile: str
    extractor_version: str
    version_key: str
    directory: str
    coverage: str
    passages: int
    files: Mapping[str, bytes] = field(repr=False)
    verified_utc: datetime = field(default=datetime.min.replace(tzinfo=UTC))
    web_url: str | None = None
    inspected_units: int | None = None
    #: The passage locators, in order (what a supersession must not lose).
    locators: tuple[str, ...] = field(default=(), repr=False)

    @property
    def completeness(self) -> Completeness:
        return Completeness(
            coverage=self.coverage,
            inspected_units=self.inspected_units,
            passages=self.passages,
            locators=frozenset(self.locators),
        )

    @property
    def metadata_path(self) -> str:
        return f"CONTENT/{self.directory}/{content.METADATA}"

    @property
    def metadata_sha256(self) -> str:
        return sha256_hex(self.files[content.METADATA])

    @property
    def size(self) -> int:
        return sum(len(data) for data in self.files.values())

    def artifact_name(self, file: str) -> str:
        return f"{self.directory}/{file}"

    def upsert(self) -> DeltaOp:
        return DeltaOp(
            "upsert",
            self.library,
            self.drive_id,
            self.item_id,
            self.source_etag,
            self.version_key,
            self.metadata_path,
            self.metadata_sha256,
            None,
        )


def without_placeholders(staged: StagedExtraction) -> StagedExtraction:
    """`staged` without its held pages' placeholders, each a `pending` gap instead.

    WP-PDI-20d corrective 3: a placeholder (`[page N: not yet extracted]`,
    `PAGE_PENDING_METHOD`) marks a page held for a later attempt in the staged
    text; it is never published as a passage (never embedded, never cited). Its
    page is recorded as a `pages N: pending` gap of the version, if the
    extraction's gaps do not already list it, and the coverage is partial.
    """
    held = [
        page
        for page in (placeholder_page(p.locator, p.extraction_method) for p in staged.passages)
        if page is not None
    ]
    kept = tuple(
        p for p in staged.passages if placeholder_page(p.locator, p.extraction_method) is None
    )
    if len(kept) == len(staged.passages):
        return staged
    missing = sorted(set(held) - pending_gap_pages(staged.gaps))
    gaps = (*staged.gaps, f"pages {page_ranges(missing)}: {PENDING}") if missing else staged.gaps
    coverage = "partial" if staged.coverage == "complete_for_profile" else staged.coverage
    return replace(staged, passages=kept, gaps=gaps, coverage=coverage)


def object_coverage(staged: StagedExtraction) -> tuple[str, tuple[str, ...]]:
    """The object's coverage and gaps: the extraction's, never better than its text."""
    coverage = staged.coverage if staged.coverage in content.COVERAGE_RANK else "unavailable"
    gaps = [gap[: content.MAX_GAP] for gap in staged.gaps if gap]
    truncated = staged.truncated or any(passage.truncated for passage in staged.passages)
    if truncated:
        gaps.append("truncated: extraction limits cut text")
        if coverage == "complete_for_profile":
            coverage = "partial"
    if len(gaps) > MAX_GAPS:
        dropped = len(gaps) - (MAX_GAPS - 1)
        gaps = [*gaps[: MAX_GAPS - 1], f"gaps_truncated: {dropped} more"]
    return coverage, tuple(gaps)


#: The fewest bytes a placeholder (a held page, never published) may stand for.
_PLACEHOLDER_CHARS: Final = 64


def over_content_limits(candidate: Candidate, limits: content.ContentLimits) -> bool:
    """Whether the candidate's object is surely past the admission's bounds.

    WP-PDI-20e corrective 2: decided from the staged counts alone, before the
    text is read. Lower bounds only (a pending page may be a placeholder that is
    never published; each row's fixed fields and its text in UTF-8 are at
    least their characters), so a refusal here is one `build_object` would make
    too; what passes is checked exactly while it is built.
    """
    pending = pending_pages(candidate.gaps)
    rows = max(0, candidate.passages - pending)
    if rows > min(limits.max_passage_rows, content.MAX_ROWS_PER_TABLE):
        return True
    fixed = len(
        canonical_json(
            {
                "drive_id": candidate.drive_id,
                "item_id": candidate.item_id,
                "source_etag": candidate.source_etag,
                "source_sha256": candidate.sha256,
                "locator": "",
                "text": "",
                "extractor_version": "",
                "extraction_method": "",
                "coverage": "",
            }
        )
    )
    least = max(0, candidate.chars - pending * _PLACEHOLDER_CHARS) + rows * (fixed + 1)
    return least > limits.max_decompressed_bytes


def build_object(
    registry: Registry,
    source: SourceVersion,
    staged: StagedExtraction,
    classification: Sequence[ClassificationValue] = (),
    *,
    recorded_verified_utc: datetime | None = None,
    recorded_web_url: str | None = None,
    reuse_recorded: bool = False,
    limits: content.ContentLimits | None = None,
) -> BuiltObject:
    """The exact bytes of one object (module docstring), validated before return.

    `recorded_*` (with `reuse_recorded`) are the values this version key was
    first written with: metadata is rebuilt byte-identical, never re-stamped.
    WP-PDI-20e corrective 2: the passages are encoded and compressed one at a
    time, and an object past the admission's `limits` (rows, decompressed
    bytes) is refused (`content_too_large`) as soon as it passes them.
    """
    bounds = limits or content.ContentLimits()
    if (
        source.binding_status != _VERIFIED
        or source.binding_etag != source.source_etag
        or source.binding_sha256 != source.source_sha256
    ):
        raise UnboundSourceError("the source version is not bound verified to these bytes")
    if source.library not in registry.libraries:
        raise ContractError(contract.ContractFailure.LIBRARY_SCOPE_MISMATCH)
    staged = without_placeholders(staged)
    if not staged.passages:
        raise ContractError(contract.ContractFailure.PASSAGE_INVALID)
    coverage, gaps = object_coverage(staged)
    extractor = staged.extractor_version
    rows = len(staged.passages)
    if rows > min(bounds.max_passage_rows, content.MAX_ROWS_PER_TABLE):
        raise ContractError(contract.ContractFailure.CONTENT_TOO_LARGE)
    lines = (
        canonical_json(
            {
                "drive_id": source.drive_id,
                "item_id": source.item_id,
                "source_etag": source.source_etag,
                "source_sha256": source.source_sha256,
                "locator": passage.locator,
                "text": passage.text,
                "extractor_version": extractor,
                "extraction_method": passage.extraction_method,
                "coverage": passage.coverage,
            }
        )
        + b"\n"
        for passage in staged.passages
    )
    stream = deterministic_gzip_stream(lines, max_bytes=bounds.max_decompressed_bytes)
    payload: dict[str, tuple[bytes, int | None]] = {content.PASSAGES: (stream, rows)}
    labelled = classification_document(source, staged, classification)
    if labelled is not None:
        payload[content.CLASSIFICATION] = (document_bytes(labelled), None)
    digest = payload_sha256(
        [
            {"name": name, "sha256": sha256_hex(data), "bytes": len(data)}
            for name, (data, _) in payload.items()
        ]
    )
    key = version_key(
        project_number=registry.project_number,
        drive_id=source.drive_id,
        item_id=source.item_id,
        source_etag=source.source_etag,
        source_sha256=source.source_sha256,
        extraction_profile=staged.profile,
        extractor_version=extractor,
        payload_sha256=digest,
    )
    directory = content_object_dir(source.library, source.item_id, key)
    verified = recorded_verified_utc if reuse_recorded and recorded_verified_utc else None
    verified = verified or source.verified_utc
    web_url = recorded_web_url if reuse_recorded else source.web_url
    # One selection for both documents: the metadata names exactly the model and
    # prompt `classification.json` does (`None` without a used model).
    model_version = None if labelled is None else labelled["model_version"]
    prompt_version = None if labelled is None else labelled["prompt_version"]
    metadata = {
        "contract": "pdi-content-object-v1",
        "project_number": registry.project_number,
        "folder_code": registry.folder_code,
        "my_pa_project_id": registry.my_pa_project_id,
        "library": source.library,
        "drive_id": source.drive_id,
        "item_id": source.item_id,
        "source_etag": source.source_etag,
        "source_sha256": source.source_sha256,
        "version_key": key,
        "source_verified_utc": format_utc(verified),
        "source_web_url": web_url,
        "extraction_profile": staged.profile,
        "extractor_version": extractor,
        "coverage": coverage,
        "inspected_units": staged.inspected_units,
        "total_units": staged.total_units,
        "gaps": list(gaps),
        "payload_sha256": digest,
        "artifacts": [
            {
                "name": name,
                "path": f"CONTENT/{directory}/{name}",
                "bytes": len(data),
                "sha256": sha256_hex(data),
                "rows": rows,
            }
            for name, (data, rows) in sorted(payload.items())
        ],
        "model_version": model_version,
        "prompt_version": prompt_version,
    }
    files = {name: data for name, (data, _) in payload.items()}
    files[content.METADATA] = document_bytes(metadata)
    built = BuiltObject(
        library=source.library,
        drive_id=source.drive_id,
        item_id=source.item_id,
        source_etag=source.source_etag,
        source_sha256=source.source_sha256,
        extraction_profile=staged.profile,
        extractor_version=extractor,
        version_key=key,
        directory=directory,
        coverage=coverage,
        passages=rows,
        files=files,
        verified_utc=verified,
        web_url=web_url,
        inspected_units=staged.inspected_units,
        locators=tuple(passage.locator for passage in staged.passages),
    )
    validate_object(registry, built, bounds)
    return built


def adopt_metadata(registry: Registry, built: BuiltObject, existing: bytes) -> BuiltObject:
    """`built` carrying the metadata already written for its version key.

    The version key covers the payload, so an existing folder of that key holds
    the same passages and classification; only metadata fields outside the
    payload (gaps, inspected units, verification time) can differ between two
    builds. The folder is write-once and the catalog cites the metadata first
    written, so a rebuild adopts those bytes instead of citing new ones. Refused
    (`ContractError`, `object_mismatch`) unless `existing` is valid metadata of
    this very object: same folder, identity, version key and payload files.
    """
    if existing == built.files[content.METADATA]:
        return built
    meta = content.metadata(existing, registry, directory=built.directory)
    payload = {name: data for name, data in built.files.items() if name != content.METADATA}
    declared = {a.name: (a.bytes, a.sha256) for a in meta.artifacts}
    if (
        (meta.drive_id, meta.item_id, meta.source_etag, meta.source_sha256)
        != (built.drive_id, built.item_id, built.source_etag, built.source_sha256)
        or (meta.version_key, meta.extraction_profile, meta.extractor_version)
        != (built.version_key, built.extraction_profile, built.extractor_version)
        or declared != {name: (len(data), sha256_hex(data)) for name, data in payload.items()}
    ):
        raise ContractError(contract.ContractFailure.OBJECT_MISMATCH)
    adopted = replace(
        built,
        files={**payload, content.METADATA: existing},
        coverage=meta.coverage,
        inspected_units=meta.inspected_units,
        verified_utc=meta.source_verified_utc,
        web_url=meta.source_web_url,
    )
    validate_object(registry, adopted)
    return adopted


@dataclass(frozen=True, slots=True)
class Completeness:
    """What a supersession compares: coverage, inspected units, passages, locators."""

    coverage: str
    inspected_units: int | None
    passages: int
    locators: frozenset[str]


def more_complete(new: Completeness, old: Completeness) -> bool:
    """Whether a rebuild of the same source version is strictly more complete.

    Deterministic and antisymmetric (two builds can never each supersede the
    other, so an unchanged source version cannot flap):

    1. a better coverage rank (`content.COVERAGE_RANK`, `complete_for_profile`
       best) is more complete on its own -- a later extraction without a
       deadline gap always supersedes a partial one;
    2. a worse coverage rank never is;
    3. at an equal rank the rebuild must lose nothing -- every locator of the
       old object is kept, and neither its passages nor its inspected units
       (a missing count is 0) are fewer -- and must gain something: more
       passages or more inspected units.

    Anything else (fewer pages inspected, a passage lost, or only gaps or other
    metadata changed) is not more complete, and the valid object is kept.
    """
    rank = content.COVERAGE_RANK
    worst = len(rank)
    new_rank, old_rank = rank.get(new.coverage, worst), rank.get(old.coverage, worst)
    if new_rank != old_rank:
        return new_rank < old_rank
    new_units, old_units = new.inspected_units or 0, old.inspected_units or 0
    if not old.locators <= new.locators:
        return False
    if new.passages < old.passages or new_units < old_units:
        return False
    return new.passages > old.passages or new_units > old_units


def validate_object(
    registry: Registry, built: BuiltObject, limits: content.ContentLimits | None = None
) -> None:
    """The consumer's own checks on one built object (schema, hashes, locators, coverage)."""
    bounds = limits or content.ContentLimits()
    meta = content.metadata(built.files[content.METADATA], registry, directory=built.directory)
    for artifact in meta.artifacts:
        data = built.files[artifact.name]
        if (len(data), sha256_hex(data)) != (artifact.bytes, artifact.sha256):
            raise ContractError(contract.ContractFailure.OBJECT_MISMATCH)
    found = content.passages(built.files[content.PASSAGES], meta, bounds)
    declared = meta.artifact(content.PASSAGES)
    if declared is None or declared.rows != len(found):
        raise ContractError(contract.ContractFailure.COUNT_MISMATCH)
    if content.CLASSIFICATION in built.files:
        content.classification(built.files[content.CLASSIFICATION], meta, found)
    if set(built.files) != {content.METADATA} | {a.name for a in meta.artifacts}:
        raise ContractError(contract.ContractFailure.OBJECT_MISMATCH)


# --- classification ----------------------------------------------------------------------


def _confidence(value: float) -> str:
    if value >= 0.8:
        return "high"
    if value >= 0.5:
        return "medium"
    return "low"


def _evidence(value: ClassificationValue, texts: Mapping[str, str]) -> list[dict[str, str]]:
    """Up to `MAX_EVIDENCE` passage refs of this object, each with an exact quote."""
    found: list[dict[str, str]] = []
    for locator, quote, start, end in value.refs:
        text = texts.get(locator)
        if text is None:
            continue  # not a passage of this object: never cited
        exact: str | None = None
        if start is not None and end is not None and 0 <= start < end <= len(text):
            exact = text[start:end]
        elif quote and quote in text:
            exact = quote
        else:
            exact = text.strip()[:MAX_QUOTE] or None
        if exact is None or not exact.strip():
            continue
        found.append({"locator": locator, "quote": exact[:MAX_QUOTE]})
        if len(found) == MAX_EVIDENCE:
            break
    return found


def classification_document(
    source: SourceVersion, staged: StagedExtraction, values: Sequence[ClassificationValue]
) -> dict[str, object] | None:
    """The `pdi-classification-v1` document, or `None` where the wire has no faithful form."""
    texts = {passage.locator: passage.text for passage in staged.passages}
    doc_types = [v for v in values if v.field == "doc_type"]

    def best(method: str) -> ClassificationValue | None:
        ranked = sorted(
            (v for v in doc_types if v.method == method),
            key=lambda v: (-v.confidence, v.value),
        )
        return ranked[0] if ranked else None

    model = best("local_model")
    model_refs = [] if model is None else _evidence(model, texts)
    path = best("path_metadata")
    if model is not None and model_refs:
        method, primary, refs, confidence = (
            "content_llm",
            model.value,
            model_refs,
            _confidence(model.confidence),
        )
    elif path is not None:
        method, primary, refs, confidence = "path_fallback", path.value, [], None
    else:
        return None
    primary = primary[: content.MAX_SHORT]
    roles: list[dict[str, object]] = []
    observations: list[dict[str, object]] = []
    for value in values:
        if value.method == "path_metadata":
            continue
        cited = _evidence(value, texts)
        if not cited:
            continue
        if value.field == "role":
            roles.append({"role": value.value[: content.MAX_SHORT], "evidence": cited})
        elif value.field in ("identifier", "observation"):
            name = value.field if value.qualifier is None else f"{value.field}.{value.qualifier}"
            observations.append(
                {
                    "field": name[: content.MAX_SHORT],
                    "value": value.value,
                    "status": "observed" if value.label == "captured" else "inferred",
                    "evidence": cited,
                }
            )
    summaries = sorted(
        (v for v in values if v.field == "summary" and v.method == "local_model"),
        key=lambda v: (-v.confidence, v.value),
    )
    summary = summaries[0].value[: content.MAX_SUMMARY] if summaries else ""
    used_model = method == "content_llm" or bool(summaries)
    provenance = sorted(
        {
            (str(v.model), str(v.prompt_version))
            for v in values
            if v.method == "local_model" and v.model and v.prompt_version
        }
    )
    return {
        "contract": "pdi-classification-v1",
        "drive_id": source.drive_id,
        "item_id": source.item_id,
        "source_etag": source.source_etag,
        "source_sha256": source.source_sha256,
        "primary_role": primary,
        "secondary_roles": sorted(roles, key=canonical_json),
        "primary_evidence": refs,
        "classification_method": method,
        "confidence": confidence,
        "summary": summary,
        "observations": sorted(observations, key=canonical_json),
        "model_version": provenance[0][0] if used_model and provenance else None,
        "prompt_version": provenance[0][1] if used_model and provenance else None,
    }


# --- the delta, its compaction and its replay ------------------------------------------


@dataclass(frozen=True, slots=True)
class DeltaOp:
    """One `content-delta.jsonl` row this writer emits (always naming one object)."""

    operation: str
    library: str
    drive_id: str
    item_id: str
    source_etag: str
    version_key: str
    metadata_path: str
    metadata_sha256: str
    reason: str | None

    def row(self) -> dict[str, object]:
        return {
            "operation": self.operation,
            "library": self.library,
            "drive_id": self.drive_id,
            "item_id": self.item_id,
            "source_etag": self.source_etag,
            "metadata_path": self.metadata_path,
            "metadata_sha256": self.metadata_sha256,
            "reason": self.reason,
        }

    def to_json(self) -> dict[str, object]:
        return {**self.row(), "version_key": self.version_key}

    @classmethod
    def from_json(cls, raw: Mapping[str, object]) -> DeltaOp:
        reason = raw.get("reason")
        return cls(
            operation=str(raw["operation"]),
            library=str(raw["library"]),
            drive_id=str(raw["drive_id"]),
            item_id=str(raw["item_id"]),
            source_etag=str(raw["source_etag"]),
            version_key=str(raw["version_key"]),
            metadata_path=str(raw["metadata_path"]),
            metadata_sha256=str(raw["metadata_sha256"]),
            reason=None if reason is None else str(reason),
        )


@dataclass(frozen=True, slots=True)
class NativeObject:
    """One object this writer published: what replay and invalidation decisions need."""

    version_key: str
    library: str
    drive_id: str
    item_id: str
    source_etag: str
    source_sha256: str
    extraction_profile: str
    metadata_path: str
    metadata_sha256: str

    def upsert(self) -> DeltaOp:
        """Make this stored object valid again, citing its own stored metadata."""
        return DeltaOp(
            "upsert",
            self.library,
            self.drive_id,
            self.item_id,
            self.source_etag,
            self.version_key,
            self.metadata_path,
            self.metadata_sha256,
            None,
        )

    def invalidate(self, reason: str) -> DeltaOp:
        return DeltaOp(
            "invalidate",
            self.library,
            self.drive_id,
            self.item_id,
            self.source_etag,
            self.version_key,
            self.metadata_path,
            self.metadata_sha256,
            reason,
        )


def compact(ops: Iterable[DeltaOp]) -> tuple[DeltaOp, ...]:
    """The shortest row list with the same fold: the last row per object wins.

    Rows of one delta apply in order, and every writer row names one object, so
    only each object's last row has an effect; it keeps its first position's
    order among the survivors (stable, deterministic output).
    """
    rows = list(ops)
    last = {op.version_key: index for index, op in enumerate(rows)}
    return tuple(op for index, op in enumerate(rows) if last[op.version_key] == index)


def fold(
    valid: Mapping[str, NativeObject],
    ops: Iterable[DeltaOp],
    known: Mapping[str, NativeObject],
) -> dict[str, NativeObject]:
    """Replay rows over a valid-object map: an upsert makes valid, an invalidation not."""
    state = dict(valid)
    for op in ops:
        if op.operation == "upsert":
            found = known.get(op.version_key) or state.get(op.version_key)
            if found is None:
                raise ValueError("an upsert names an object the replay does not know")
            state[op.version_key] = found
        else:
            state.pop(op.version_key, None)
    return state


# --- the generation and its pointer ------------------------------------------------------


@dataclass(frozen=True, slots=True)
class IndexDependency:
    """The capture INDEX a generation depends on: the active INDEX the bindings were made on."""

    publication_id: str
    libraries: Mapping[str, Mapping[str, object]]
    source_state: str
    source_manifest_sha256: str | None
    source_last_sync_et: str | None
    source_observed_utc: datetime


@dataclass(frozen=True, slots=True)
class BuiltGeneration:
    """One generation's bytes: its delta and envelope, and the pointer's previous id."""

    publication_id: str
    predecessor: str | None
    index_publication_id: str
    delta: bytes = field(repr=False)
    envelope: bytes = field(repr=False)
    ops: tuple[DeltaOp, ...] = ()
    objects: tuple[BuiltObject, ...] = ()

    @property
    def prefix(self) -> str:
        return contract.publication_prefix(PublicationKind.CONTENT, self.publication_id)


def build_generation(
    registry: Registry,
    registry_bytes: bytes,
    index: IndexDependency,
    predecessor: str | None,
    ops: Sequence[DeltaOp],
    objects: Sequence[BuiltObject],
    *,
    created: datetime,
    run_reference: str | None,
) -> BuiltGeneration:
    """One CONTENT generation over `ops` introducing `objects` (validated before return).

    `objects` are the folders this generation introduces (never one the catalog
    already holds); every one must be upserted by a row. Dependencies are the
    capture INDEX and the predecessor (none for the first), sorted.
    """
    rows = compact(ops)
    if not rows:
        raise ValueError("a generation carries at least one row")
    delta = b"".join(canonical_json(op.row()) + b"\n" for op in rows)
    registry_sha = sha256_hex(registry_bytes)
    artifacts: list[dict[str, object]] = [
        {
            "name": contract.CONTENT_DELTA,
            "path": "",
            "bytes": len(delta),
            "sha256": sha256_hex(delta),
            "rows": len(rows),
        }
    ]
    for built in objects:
        for file, data in sorted(built.files.items()):
            name = built.artifact_name(file)
            artifacts.append(
                {
                    "name": name,
                    "path": f"CONTENT/{name}",
                    "bytes": len(data),
                    "sha256": sha256_hex(data),
                    "rows": built.passages if file == content.PASSAGES else None,
                }
            )
    dependencies = sorted([index.publication_id] + ([predecessor] if predecessor else []))
    identifier = contract.publication_id(
        registry.project_number, "content", registry_sha, artifacts, dependencies
    )
    prefix = contract.publication_prefix(PublicationKind.CONTENT, identifier)
    artifacts[0]["path"] = f"{prefix}/{contract.CONTENT_DELTA}"
    sides = sorted({op.library for op in rows} | {built.library for built in objects})
    libraries: dict[str, object] = {}
    for side in sides:
        scope = registry.libraries[side]
        captured = index.libraries.get(side, {})
        libraries[side] = {
            "drive_id": scope.drive_id,
            "delta_scope": scope.delta_scope,
            "sync_state": captured.get("sync_state", "not_observed"),
            "last_success_utc": captured.get("last_success_utc"),
            "item_index_sha256": captured.get("item_index_sha256"),
            "coverage_state": "incremental_delta",
            "counts": {"rows": sum(1 for op in rows if op.library == side)},
        }
    envelope = {
        "contract": "pdi-publication-v1",
        "kind": "content",
        "publication_id": identifier,
        "project_number": registry.project_number,
        "folder_code": registry.folder_code,
        "my_pa_project_id": registry.my_pa_project_id,
        "registry_revision": registry.registry_revision,
        "registry_sha256": registry_sha,
        "created_utc": format_utc(created),
        "source_observed_utc": format_utc(index.source_observed_utc),
        "producer": {
            "name": PRODUCER_NAME,
            "version": WRITER_VERSION,
            "run_reference": run_reference,
        },
        "source": {
            "state": index.source_state,
            "manifest_sha256": index.source_manifest_sha256,
            "last_sync_et": index.source_last_sync_et,
            "observation_basis": OBSERVATION_BASIS,
        },
        "coverage_state": "incremental_delta",
        "libraries": libraries,
        "artifacts": sorted(artifacts, key=lambda a: str(a["name"])),
        "dependencies": dependencies,
        "warnings": [],
        "coverage_notes": [],
    }
    data = document_bytes(envelope)
    generation = BuiltGeneration(
        publication_id=identifier,
        predecessor=predecessor,
        index_publication_id=index.publication_id,
        delta=delta,
        envelope=data,
        ops=rows,
        objects=tuple(objects),
    )
    validate_generation(registry, registry_bytes, generation)
    return generation


def validate_generation(
    registry: Registry, registry_bytes: bytes, generation: BuiltGeneration
) -> contract.Envelope:
    """The consumer's envelope and delta checks, plus every introduced object upserted."""
    envelope = contract.envelope(
        generation.envelope,
        PublicationKind.CONTENT,
        registry,
        sha256_hex(registry_bytes),
        expected_publication_id=generation.publication_id,
    )
    rows = content.delta_rows(generation.delta, registry, content.ContentLimits())
    delta_ref = envelope.artifact(contract.CONTENT_DELTA)
    if delta_ref is None or delta_ref.rows != len(rows):
        raise ContractError(contract.ContractFailure.COUNT_MISMATCH)
    upserted = {op.version_key for op in generation.ops if op.operation == "upsert"}
    if {built.version_key for built in generation.objects} - upserted:
        raise ContractError(contract.ContractFailure.ARTIFACT_UNREFERENCED)
    return envelope


def pointer_bytes(
    registry: Registry,
    generation_id: str,
    envelope: bytes,
    *,
    committed: datetime,
    source_observed: datetime,
    previous: str | None,
) -> bytes:
    """`CONTENT/manifest.json` naming one generation (validated before return)."""
    data = document_bytes(
        {
            "contract": "pdi-current-pointer-v1",
            "kind": "content",
            "project_number": registry.project_number,
            "folder_code": registry.folder_code,
            "my_pa_project_id": registry.my_pa_project_id,
            "publication_id": generation_id,
            "publication_path": (
                f"{contract.publication_prefix(PublicationKind.CONTENT, generation_id)}"
                "/publication.json"
            ),
            "publication_sha256": sha256_hex(envelope),
            "committed_utc": format_utc(committed),
            "source_observed_utc": format_utc(source_observed),
            "previous_publication_id": previous,
        }
    )
    contract.pointer(data, PublicationKind.CONTENT, registry)
    return data


# --- the writer's durable records (what the store returns) -------------------------------


@dataclass(frozen=True, slots=True)
class WriterState:
    """One project's writer claim, lease and attempt state."""

    project_id: str
    enabled: bool
    lease_until: datetime | None
    attempts: int
    failures: int
    next_attempt_at: datetime | None
    failure_code: str | None
    last_outcome: str | None
    last_publication_id: str | None
    last_admitted_publication_id: str | None


@dataclass(frozen=True, slots=True)
class Candidate:
    """One current item whose verified bytes have staged text (the eligibility join)."""

    library: str
    drive_id: str
    item_id: str
    source_etag: str
    web_url: str | None
    sha256: str
    binding_status: str
    binding_etag: str
    binding_sha256: str | None
    verified_utc: datetime
    extractor_id: str
    profile: str
    engine_version: str | None
    coverage: str
    inspected_units: int | None
    total_units: int | None
    gaps: tuple[str, ...]
    truncated: bool
    staged_attempt: int
    #: What the classification input was (`none` when no eligible native record).
    classification_marker: str
    #: An item with no valid object of ours at all (new or changed, before rebuilds).
    fresh: bool = True
    #: The staged passages and their characters (WP-PDI-20e corrective 2): what
    #: the writer checks against the admission's bounds before reading the text.
    passages: int = 0
    chars: int = 0

    @property
    def build_key(self) -> str:
        return sha256_hex(
            canonical_json(
                [
                    self.library,
                    self.drive_id,
                    self.item_id,
                    self.source_etag,
                    self.sha256,
                    self.extractor_id,
                    self.profile,
                    self.engine_version,
                    self.staged_attempt,
                    self.classification_marker,
                    WRITER_VERSION,
                ]
            )
        )

    def source(self) -> SourceVersion:
        return SourceVersion(
            library=self.library,
            drive_id=self.drive_id,
            item_id=self.item_id,
            source_etag=self.source_etag,
            source_sha256=self.sha256,
            binding_status=self.binding_status,
            binding_etag=self.binding_etag,
            binding_sha256=self.binding_sha256,
            verified_utc=self.verified_utc,
            web_url=self.web_url,
        )


@dataclass(frozen=True, slots=True)
class ItemRecord:
    """A build key's outcome: the object built for it, or a counted failure."""

    build_key: str
    status: str
    reason: str | None
    attempts: int
    failures: int
    next_attempt_at: datetime | None
    version_key: str | None
    verified_utc: datetime | None
    web_url: str | None
    metadata_sha256: str | None


@dataclass(frozen=True, slots=True)
class GenerationRecord:
    """One generation the writer staged (state `staged`, `committed`, `admitted`, `refused`)."""

    publication_id: str
    predecessor: str | None
    index_publication_id: str
    state: str
    ops: tuple[DeltaOp, ...]
    pointer_version: str | None


@dataclass(frozen=True, slots=True)
class BindingFact:
    """An item's binding now, and the eTag it is current at (if it is current at all)."""

    status: str | None
    etag: str | None
    sha256: str | None
    current_etag: str | None


def binding_violation(obj: NativeObject, fact: BindingFact | None) -> str | None:
    """Why a valid object of ours may no longer be current evidence, or `None`.

    Only an object whose exact source version is still the item's current one
    matters (an older version is history and never current). For it, the
    binding must be `verified` at that eTag over the same bytes; anything else
    (`conflict`, `revoked`, `missing_local`, ...; or other bytes) is a violation
    named `binding_<status>` / `binding_bytes_changed`.
    """
    if fact is None or fact.current_etag != obj.source_etag:
        return None
    if fact.status is None or fact.etag != obj.source_etag:
        return "binding_missing"
    if fact.status != _VERIFIED:
        return f"binding_{fact.status}"
    if fact.sha256 != obj.source_sha256:
        return "binding_bytes_changed"
    return None


def strict_binding_violation(obj: NativeObject, fact: BindingFact | None) -> str | None:
    """`binding_violation` for an object a generation promotes, current or not.

    An object the chain being activated upserts must be bound `verified` at its
    own eTag over the same bytes whether or not that version is still current:
    nothing is made valid without its binding.
    """
    if fact is None or fact.status is None:
        return "binding_missing"
    if fact.etag != obj.source_etag:
        return "binding_version_changed"
    if fact.status != _VERIFIED:
        return f"binding_{fact.status}"
    if fact.sha256 != obj.source_sha256:
        return "binding_bytes_changed"
    return None

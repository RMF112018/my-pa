"""PDI-PUB v1.0.0 CONTENT as the native consumer validates it (WP-PDI-2, PDI-PLAT-07/08).

Pure domain: bytes and parsed JSON in, typed values out or a `ContractError`
with a closed `ContractFailure` code that never quotes a value, a path or a row.
Nothing here reads a file, persists or reads a clock.

**Identity** (PDI-PUB section 5.3; the formulas live in
`consumer_interpretation`, pending producer confirmation, and are re-exported
here). An immutable content object is keyed by
`(project_number, drive_id, item_id, source_etag, source_sha256,
extraction_profile/extractor_version, payload_sha256)`.

* `payload_sha256` is the SHA-256 of the canonical JSON (the contract's
  `canonical_json`) of the object's artifact descriptors -- `name`, `sha256`,
  `bytes`, sorted by name -- *excluding* `metadata.json`, so the metadata can
  bind the payload without circularity. The names are the bare file names
  (`passages.jsonl.gz`, `classification.json`).
* `version_key` is `v_` plus the SHA-256 of the canonical JSON object of those
  eight values under the metadata's own field names.
* The object folder is `LIBRARIES/<side>/<item-segment>/<version_key>` where the
  segment is the item id itself when it is a safe ASCII identifier, else `i_`
  plus the SHA-256 of its UTF-8 bytes (`consumer_interpretation.item_segment`).

**Payloads.** `metadata.json` binds the passages and classification digests
(its `artifacts`); `passages.jsonl.gz` is a deterministic gzip (`mtime` 0, one
member, no trailing bytes) of UTF-8 JSONL, one passage per line, decompressed
under explicit byte, row and ratio limits (`ContentLimits`) *before* anything is
parsed, so an over-limit or bomb-shaped stream is refused in bounded memory. A
locator is at most 300 characters and unique within the object; text at most
20,000. Every catalog CHECK bound is enforced here (`field_too_long`). Text is
untrusted evidence: it is stored and returned, never executed or followed.

**Delta.** `content-delta.jsonl` rows `upsert` an object (its metadata path and
digest) or `invalidate` one object or a whole source version with an explicit
reason. A missing row is not a deletion.

**Fold.** `apply_delta` is the one rule that turns ordered delta rows into the
latest record per object (`valid` / `invalidated`); the store's incremental
state, a full replay and a replay from a checkpoint all use it, so they agree by
construction (and a test proves they do).

**Chain.** `resolve_chain` walks predecessors from a new generation back to the
active head, refusing a fork, a cycle or an unbounded walk.
"""

from __future__ import annotations

import zlib
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Final

from my_pa.domain.project_documents.consumer_interpretation import (
    content_object_dir,
    item_segment,
    payload_sha256,
    version_key,
)
from my_pa.domain.project_documents.contract import (
    MAX_IDENTITY_CHARS,
    ContractError,
    ContractFailure,
    Registry,
    canonical_json,
    content_object_name,
    load_json,
    parse_utc,
    sha256_hex,
)

__all__ = [
    "CLASSIFICATION",
    "COVERAGE_RANK",
    "COVERAGE_STATES",
    "EVIDENCE_LABELS",
    "HISTORICAL",
    "METADATA",
    "PASSAGES",
    "SOURCE_PASSAGE_AS_CAPTURED",
    "Classification",
    "ClassificationRow",
    "ContentLimits",
    "ContentMetadata",
    "DeltaRow",
    "ObjectArtifact",
    "ObjectIdentity",
    "ObjectState",
    "ObjectStatus",
    "Passage",
    "ResolvedRow",
    "apply_delta",
    "classification",
    "delta_rows",
    "gunzip_bounded",
    "gunzip_lines",
    "gzip_rows",
    "metadata",
    "passages",
    "passages_from_jsonl",
    "payload_sha256",
    "resolve_chain",
    "split_passage",
    "state_digest",
    "version_key",
    "withholding",
]

METADATA: Final = "metadata.json"
PASSAGES: Final = "passages.jsonl.gz"
CLASSIFICATION: Final = "classification.json"
#: The coverage states, best first (the deterministic variant preference).
COVERAGE_STATES: Final = ("complete_for_profile", "partial", "metadata_only", "unavailable")
COVERAGE_RANK: Final = {state: rank for rank, state in enumerate(COVERAGE_STATES)}
#: How a structured observation is labelled (PDI-PLAT-08). `derived` is reserved
#: for consumer-derived comparisons; nothing admitted from a producer is derived.
EVIDENCE_LABELS: Final = ("captured", "advisory", "derived", "inferred", "unknown")
#: The evidence label of every captured passage; never `live_source_verified`.
SOURCE_PASSAGE_AS_CAPTURED: Final = "source_passage_as_captured"
HISTORICAL: Final = "historical"

#: Catalog CHECK bounds (the WP-PDI-2 revision), enforced before any insert.
MAX_LOCATOR: Final = 300
MAX_TEXT: Final = 20_000
MAX_SHORT: Final = 256
MAX_ETAG: Final = 512
MAX_URL: Final = 8192
MAX_PATH: Final = 1024
MAX_REASON: Final = 512
MAX_GAP: Final = 2000
MAX_GAPS: Final = 1000
MAX_SUMMARY: Final = 500
MAX_CLASSIFICATION_ROWS: Final = 10_000
#: Integer bounds of the catalog's columns (INTEGER, and the BIGINT/CHECK bound of
#: `passages_bytes`), enforced before any insert (`integer_out_of_range`).
MAX_INT32: Final = 2**31 - 1
MAX_PASSAGES_BYTES: Final = 1024 * 1024 * 1024
#: The CHECK bound on passages per object and on delta rows per generation: every
#: JSONL read (`_jsonl`) is clamped to it, whatever the configured limit.
MAX_ROWS_PER_TABLE: Final = 1_000_000
#: How a free-text invalidation `reason` maps to an item withholding (the delta
#: schema has no reason enum): the reason's first token -- lower-cased, up to the
#: first `:` or whitespace, `-` read as `_` -- names it. Anything else withholds
#: nothing beyond the invalidated object.
WITHHOLDING_REASONS: Final = {
    "access_revoked": "access_revoked",
    "out_of_scope": "out_of_scope",
    "removed": "removed",
    "deleted": "removed",
    "deleted_confirmed": "removed",
}

_DELTA_KEYS: Final = frozenset(
    {
        "operation",
        "library",
        "drive_id",
        "item_id",
        "source_etag",
        "metadata_path",
        "metadata_sha256",
        "reason",
    }
)
_METADATA_KEYS: Final = frozenset(
    {
        "contract",
        "project_number",
        "folder_code",
        "my_pa_project_id",
        "library",
        "drive_id",
        "item_id",
        "source_etag",
        "source_sha256",
        "version_key",
        "source_verified_utc",
        "source_web_url",
        "extraction_profile",
        "extractor_version",
        "coverage",
        "inspected_units",
        "total_units",
        "gaps",
        "payload_sha256",
        "artifacts",
        "model_version",
        "prompt_version",
    }
)
_PASSAGE_KEYS: Final = frozenset(
    {
        "drive_id",
        "item_id",
        "source_etag",
        "source_sha256",
        "locator",
        "text",
        "extractor_version",
        "extraction_method",
        "coverage",
    }
)
_CLASSIFICATION_KEYS: Final = frozenset(
    {
        "contract",
        "drive_id",
        "item_id",
        "source_etag",
        "source_sha256",
        "primary_role",
        "secondary_roles",
        "primary_evidence",
        "classification_method",
        "confidence",
        "summary",
        "observations",
        "model_version",
        "prompt_version",
    }
)
_ARTIFACT_KEYS: Final = frozenset({"name", "path", "bytes", "sha256", "rows"})
_CHUNK: Final = 1024 * 1024


def _require(condition: bool, code: ContractFailure) -> None:
    if not condition:
        raise ContractError(code)


def _obj(value: object, keys: frozenset[str], code: ContractFailure) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != keys:
        raise ContractError(code)
    return value


def _text(
    value: object,
    code: ContractFailure,
    *,
    limit: int,
    minimum: int = 0,
) -> str:
    """A string of at least `minimum` characters; longer than `limit` is `field_too_long`.

    (A NUL never reaches here: `contract.load_json` refuses one in any string.)
    """
    if not isinstance(value, str) or len(value) < minimum:
        raise ContractError(code)
    _require(len(value) <= limit, ContractFailure.FIELD_TOO_LONG)
    return value


def _opt_text(value: object, code: ContractFailure, *, limit: int) -> str | None:
    return None if value is None else _text(value, code, limit=limit)


def _hex64(value: object, code: ContractFailure) -> str:
    if not isinstance(value, str) or len(value) != 64 or set(value) - set("0123456789abcdef"):
        raise ContractError(code)
    return value


def _count(value: object, code: ContractFailure, *, maximum: int = MAX_INT32) -> int | None:
    """A nonnegative integer (or `None`); above the catalog's column bound is out of range."""
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise ContractError(code)
    _require(value <= maximum, ContractFailure.INTEGER_OUT_OF_RANGE)
    return value


def _jsonl(data: bytes, code: ContractFailure, max_rows: int) -> list[object]:
    """Strict UTF-8 JSONL: one JSON value per line, no blank line, an optional final newline."""
    lines = data.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    _require(len(lines) <= min(max_rows, MAX_ROWS_PER_TABLE), ContractFailure.CONTENT_TOO_LARGE)
    return [_jsonl_record(line, code) for line in lines]


def _jsonl_record(line: bytes, code: ContractFailure) -> object:
    _require(bool(line.strip()), code)
    try:
        line.decode("utf-8")
    except UnicodeDecodeError:
        raise ContractError(code) from None
    _require(not line.startswith(b"\xef\xbb\xbf"), code)
    return load_json(line, failure=code)


def _jsonl_stream(lines: Iterable[bytes], code: ContractFailure) -> Iterator[object]:
    """`_jsonl`'s records over lines produced one at a time (WP-PDI-20e corrective 2);
    the caller has bounded the rows already (`gzip_rows`)."""
    for line in lines:
        yield _jsonl_record(line, code)


# --- limits --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ContentLimits:
    """Explicit bounds on one CONTENT publication (all refusals are closed codes)."""

    #: The most bytes one `passages.jsonl.gz` may decompress to (WP-PDI-20e
    #: corrective 2: was 64 MiB; `MY_PA_PDI_ADMISSION_MAX_DECOMPRESSED_BYTES`).
    max_decompressed_bytes: int = 512 * 1024 * 1024
    #: The most passages one object may hold (corrective 2: was 50,000; the
    #: table ceiling, `MY_PA_PDI_ADMISSION_MAX_PASSAGE_ROWS`).
    max_passage_rows: int = MAX_ROWS_PER_TABLE
    #: Decompressed size may exceed `max_ratio` x compressed size only below the floor.
    max_ratio: int = 100
    ratio_floor_bytes: int = 1024 * 1024
    #: The most rows one `content-delta.jsonl` may hold.
    max_delta_rows: int = 10_000
    #: The most unadmitted generations one chain walk may resolve (envelopes only).
    max_chain_depth: int = 1024
    #: The most generations one pass admits: the oldest prefix from the head.
    generations_per_pass: int = 16


def gunzip_bounded(data: bytes, limits: ContentLimits) -> bytes:
    """Decompress a deterministic single-member gzip under byte and ratio limits.

    The header must be gzip/deflate with `mtime` 0 (a reserved flag bit is
    refused by zlib's own header check, pinned by a test); one member only, no
    trailing bytes, not truncated (`gzip_invalid`). Output is produced a bounded
    chunk at a time and refused (`content_too_large`) the moment it passes the
    byte limit or the ratio limit, so a bomb never materializes.
    """
    _require(len(data) >= 18 and data[:3] == b"\x1f\x8b\x08", ContractFailure.GZIP_INVALID)
    _require(data[4:8] == b"\x00\x00\x00\x00", ContractFailure.GZIP_INVALID)
    ceiling = min(
        limits.max_decompressed_bytes,
        max(limits.ratio_floor_bytes, limits.max_ratio * len(data)),
    )
    stream = zlib.decompressobj(wbits=31)
    pending = data
    out: list[bytes] = []
    total = 0
    try:
        while True:
            chunk = stream.decompress(pending, _CHUNK)
            total += len(chunk)
            _require(total <= ceiling, ContractFailure.CONTENT_TOO_LARGE)
            out.append(chunk)
            pending = stream.unconsumed_tail
            if stream.eof:
                break
            _require(bool(pending) or bool(chunk), ContractFailure.GZIP_INVALID)
    except zlib.error:
        raise ContractError(ContractFailure.GZIP_INVALID) from None
    _require(not stream.unused_data, ContractFailure.GZIP_INVALID)
    return b"".join(out)


def _gunzip_chunks(data: bytes, limits: ContentLimits) -> Iterator[bytes]:
    """`gunzip_bounded`'s checks, its output produced a bounded chunk at a time."""
    _require(len(data) >= 18 and data[:3] == b"\x1f\x8b\x08", ContractFailure.GZIP_INVALID)
    _require(data[4:8] == b"\x00\x00\x00\x00", ContractFailure.GZIP_INVALID)
    ceiling = min(
        limits.max_decompressed_bytes,
        max(limits.ratio_floor_bytes, limits.max_ratio * len(data)),
    )
    stream = zlib.decompressobj(wbits=31)
    pending = data
    total = 0
    try:
        while True:
            chunk = stream.decompress(pending, _CHUNK)
            total += len(chunk)
            _require(total <= ceiling, ContractFailure.CONTENT_TOO_LARGE)
            pending = stream.unconsumed_tail
            if chunk:
                yield chunk
            if stream.eof:
                break
            _require(bool(pending) or bool(chunk), ContractFailure.GZIP_INVALID)
    except zlib.error:
        raise ContractError(ContractFailure.GZIP_INVALID) from None
    _require(not stream.unused_data, ContractFailure.GZIP_INVALID)


def gzip_rows(data: bytes, limits: ContentLimits) -> int:
    """The JSONL rows of a gzip stream, checked whole as `gunzip_bounded` checks it.

    WP-PDI-20e corrective 2: one pass that holds a chunk at a time, so a stream
    is judged (`gzip_invalid`, `content_too_large`) before any row is parsed,
    exactly as when it was decompressed whole.
    """
    rows = 0
    last = b"\n"
    for chunk in _gunzip_chunks(data, limits):
        rows += chunk.count(b"\n")
        last = chunk[-1:]
    return rows + (last != b"\n")


def gunzip_lines(data: bytes, limits: ContentLimits) -> Iterator[bytes]:
    """`gunzip_bounded`'s output as its JSONL lines, produced a chunk at a time.

    Only the line being completed is buffered, never the whole document. An
    empty final line (a trailing newline) is dropped, as `_jsonl` does; a blank
    line in the middle is yielded (and refused there).
    """
    partial = b""
    for chunk in _gunzip_chunks(data, limits):
        lines = (partial + chunk).split(b"\n")
        partial = lines.pop()
        yield from lines
    if partial:
        yield partial


# --- delta ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DeltaRow:
    """One `content-delta.jsonl` row, exactly as published (its origin)."""

    row_no: int
    operation: str
    library: str
    drive_id: str
    item_id: str
    source_etag: str
    metadata_path: str | None
    metadata_sha256: str | None
    reason: str | None

    @property
    def identity(self) -> ObjectIdentity:
        return ObjectIdentity(self.drive_id, self.item_id, self.source_etag)


def delta_rows(data: bytes, reg: Registry, limits: ContentLimits) -> tuple[DeltaRow, ...]:
    """Parse and validate a content delta against the registry (schema, scope, paths)."""
    code = ContractFailure.DELTA_INVALID
    rows: list[DeltaRow] = []
    seen: set[tuple[str, str, str, str, str | None]] = set()
    for number, record in enumerate(_jsonl(data, code, limits.max_delta_rows), start=1):
        raw = _obj(record, _DELTA_KEYS, code)
        operation = raw["operation"]
        _require(operation in ("upsert", "invalidate"), code)
        library = raw["library"]
        _require(library in ("Team", "Shared", "Precon"), code)
        _require(library in reg.libraries, ContractFailure.LIBRARY_SCOPE_MISMATCH)
        drive = _text(raw["drive_id"], code, limit=MAX_IDENTITY_CHARS, minimum=1)
        item = _text(raw["item_id"], code, limit=MAX_IDENTITY_CHARS, minimum=1)
        etag = _text(raw["source_etag"], code, limit=MAX_ETAG, minimum=1)
        _require(drive == reg.libraries[library].drive_id, ContractFailure.LIBRARY_SCOPE_MISMATCH)
        path = _opt_text(raw["metadata_path"], code, limit=MAX_PATH)
        digest = None if raw["metadata_sha256"] is None else _hex64(raw["metadata_sha256"], code)
        reason = _opt_text(raw["reason"], code, limit=MAX_REASON)
        _require((path is None) == (digest is None), code)
        if operation == "upsert":
            _require(path is not None, code)
        else:
            _require(reason is not None and bool(reason.strip()), code)
        if path is not None:
            parsed = (
                content_object_name(path.removeprefix("CONTENT/"))
                if path.startswith("CONTENT/")
                else None
            )
            _require(
                parsed is not None
                and parsed[3] == METADATA
                and parsed[0] == library
                and parsed[1] == item_segment(item),
                ContractFailure.ARTIFACT_UNSAFE,
            )
        # The same row twice is refused; an upsert and an invalidation of one
        # object may share a delta (the schema permits it; rows apply in order).
        key = (operation, drive, item, etag, digest)
        _require(key not in seen, ContractFailure.DUPLICATE_IDENTITY)
        seen.add(key)
        rows.append(
            DeltaRow(
                row_no=number,
                operation=operation,
                library=library,
                drive_id=drive,
                item_id=item,
                source_etag=etag,
                metadata_path=path,
                metadata_sha256=digest,
                reason=reason,
            )
        )
    return tuple(rows)


# --- metadata ------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ObjectArtifact:
    name: str
    path: str
    bytes: int
    sha256: str
    rows: int | None


@dataclass(frozen=True, slots=True)
class ContentMetadata:
    """A validated `pdi-content-object-v1` metadata document."""

    library: str
    drive_id: str
    item_id: str
    source_etag: str
    source_sha256: str
    version_key: str
    source_verified_utc: datetime
    source_web_url: str | None
    extraction_profile: str
    extractor_version: str
    coverage: str
    inspected_units: int | None
    total_units: int | None
    gaps: tuple[str, ...]
    payload_sha256: str
    artifacts: tuple[ObjectArtifact, ...]
    model_version: str | None
    prompt_version: str | None

    @property
    def directory(self) -> str:
        return content_object_dir(self.library, self.item_id, self.version_key)

    @property
    def identity(self) -> ObjectIdentity:
        return ObjectIdentity(self.drive_id, self.item_id, self.source_etag)

    def artifact(self, name: str) -> ObjectArtifact | None:
        return next((a for a in self.artifacts if a.name == name), None)


def metadata(data: bytes, reg: Registry, *, directory: str) -> ContentMetadata:
    """Validate one object's metadata, its identity, its digests and its folder."""
    code = ContractFailure.METADATA_INVALID
    raw = _obj(load_json(data, failure=code), _METADATA_KEYS, code)
    _require(raw["contract"] == "pdi-content-object-v1", code)
    _require(
        (raw["project_number"], raw["folder_code"], raw["my_pa_project_id"])
        == (reg.project_number, reg.folder_code, reg.my_pa_project_id),
        ContractFailure.IDENTITY_MISMATCH,
    )
    library = raw["library"]
    _require(library in ("Team", "Shared", "Precon"), code)
    _require(library in reg.libraries, ContractFailure.LIBRARY_SCOPE_MISMATCH)
    drive = _text(raw["drive_id"], code, limit=MAX_IDENTITY_CHARS, minimum=1)
    _require(drive == reg.libraries[library].drive_id, ContractFailure.LIBRARY_SCOPE_MISMATCH)
    item = _text(raw["item_id"], code, limit=MAX_IDENTITY_CHARS, minimum=1)
    etag = _text(raw["source_etag"], code, limit=MAX_ETAG, minimum=1)
    source_sha = _hex64(raw["source_sha256"], code)
    key = raw["version_key"]
    _require(isinstance(key, str) and key.startswith("v_"), code)
    _hex64(key[2:], code)
    verified_text = _text(raw["source_verified_utc"], code, limit=64)
    try:
        verified = parse_utc(verified_text)
    except ValueError:
        raise ContractError(code) from None
    profile = _text(raw["extraction_profile"], code, limit=MAX_SHORT)
    extractor = _text(raw["extractor_version"], code, limit=MAX_SHORT)
    coverage = raw["coverage"]
    _require(coverage in COVERAGE_RANK, code)
    gaps = raw["gaps"]
    _require(isinstance(gaps, list), code)
    _require(len(gaps) <= MAX_GAPS, ContractFailure.FIELD_TOO_LONG)
    gap_values = tuple(_text(gap, code, limit=MAX_GAP) for gap in gaps)
    payload = _hex64(raw["payload_sha256"], code)
    artifacts_raw = raw["artifacts"]
    _require(isinstance(artifacts_raw, list) and len(artifacts_raw) >= 1, code)
    artifacts: list[ObjectArtifact] = []
    for value in artifacts_raw:
        artifact = _obj(value, _ARTIFACT_KEYS, code)
        name = artifact["name"]
        _require(name in (PASSAGES, CLASSIFICATION), ContractFailure.ARTIFACT_UNKNOWN)
        size = _count(
            artifact["bytes"], code, maximum=MAX_PASSAGES_BYTES if name == PASSAGES else MAX_INT32
        )
        _require(size is not None, code)
        artifacts.append(
            ObjectArtifact(
                name=name,
                path=_text(artifact["path"], code, limit=MAX_PATH, minimum=1),
                bytes=size or 0,
                sha256=_hex64(artifact["sha256"], code),
                rows=_count(artifact["rows"], code),
            )
        )
    names = [artifact.name for artifact in artifacts]
    _require(len(set(names)) == len(names) and PASSAGES in names, code)
    document = ContentMetadata(
        library=library,
        drive_id=drive,
        item_id=item,
        source_etag=etag,
        source_sha256=source_sha,
        version_key=key,
        source_verified_utc=verified,
        source_web_url=_opt_text(raw["source_web_url"], code, limit=MAX_URL),
        extraction_profile=profile,
        extractor_version=extractor,
        coverage=coverage,
        inspected_units=_count(raw["inspected_units"], code),
        total_units=_count(raw["total_units"], code),
        gaps=gap_values,
        payload_sha256=payload,
        artifacts=tuple(artifacts),
        model_version=_opt_text(raw["model_version"], code, limit=MAX_SHORT),
        prompt_version=_opt_text(raw["prompt_version"], code, limit=MAX_SHORT),
    )
    _require(
        payload
        == payload_sha256(
            [{"name": a.name, "sha256": a.sha256, "bytes": a.bytes} for a in artifacts]
        ),
        ContractFailure.PAYLOAD_MISMATCH,
    )
    recomputed = version_key(
        project_number=reg.project_number,
        drive_id=drive,
        item_id=item,
        source_etag=etag,
        source_sha256=source_sha,
        extraction_profile=profile,
        extractor_version=extractor,
        payload_sha256=payload,
    )
    _require(recomputed == key, ContractFailure.VERSION_KEY_MISMATCH)
    _require(document.directory == directory, ContractFailure.OBJECT_MISMATCH)
    for declared in artifacts:
        _require(
            declared.path == f"CONTENT/{directory}/{declared.name}", ContractFailure.ARTIFACT_UNSAFE
        )
    return document


# --- passages ------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Passage:
    """One captured passage, as published (`source_passage_as_captured`)."""

    ordinal: int
    locator: str
    text: str
    extraction_method: str
    coverage: str


def passages(data: bytes, meta: ContentMetadata, limits: ContentLimits) -> tuple[Passage, ...]:
    """Decompress (bounded) and validate one object's passages against its metadata.

    WP-PDI-20e corrective 2: streamed (`gunzip_lines`), so the decompressed
    document is never held whole beside the passages parsed from it.
    """
    rows = gzip_rows(data, limits)
    _require(
        rows <= min(limits.max_passage_rows, MAX_ROWS_PER_TABLE), ContractFailure.CONTENT_TOO_LARGE
    )
    code = ContractFailure.PASSAGE_INVALID
    return _passages(_jsonl_stream(gunzip_lines(data, limits), code), meta)


def passages_from_jsonl(
    raw: bytes, meta: ContentMetadata, limits: ContentLimits
) -> tuple[Passage, ...]:
    """Validate already (boundedly) decompressed passages JSONL against its metadata."""
    code = ContractFailure.PASSAGE_INVALID
    return _passages(_jsonl(raw, code, limits.max_passage_rows), meta)


def _passages(records: Iterable[object], meta: ContentMetadata) -> tuple[Passage, ...]:
    code = ContractFailure.PASSAGE_INVALID
    found: list[Passage] = []
    locators: set[str] = set()
    for number, record in enumerate(records, start=1):
        row = _obj(record, _PASSAGE_KEYS, code)
        _require(
            (row["drive_id"], row["item_id"], row["source_etag"], row["source_sha256"])
            == (meta.drive_id, meta.item_id, meta.source_etag, meta.source_sha256)
            and row["extractor_version"] == meta.extractor_version,
            ContractFailure.OBJECT_MISMATCH,
        )
        locator = _text(row["locator"], code, limit=MAX_LOCATOR, minimum=1)
        text = _text(row["text"], code, limit=MAX_TEXT, minimum=1)
        method = _text(row["extraction_method"], code, limit=MAX_SHORT, minimum=1)
        _require(row["coverage"] in COVERAGE_RANK, code)
        _require(locator not in locators, ContractFailure.DUPLICATE_LOCATOR)
        locators.add(locator)
        found.append(Passage(number, locator, text, method, row["coverage"]))
    return tuple(found)


def split_passage(text: str, max_chars: int) -> tuple[tuple[int, int], ...]:
    """Offsets that split a passage for indexing without losing the original.

    The spans are contiguous, cover `text` exactly once and are each at most
    `max_chars` long (preferring to break after whitespace in a span's second
    half). WP-PDI-4 persists them against the passage's own locator; a span
    never invents a page or other locator of its own.
    """
    if max_chars < 1:
        raise ValueError("max_chars must be positive")
    spans: list[tuple[int, int]] = []
    start = 0
    while start < len(text):
        end = min(start + max_chars, len(text))
        if end < len(text):
            cut = max(
                (i + 1 for i in range(start + max_chars // 2, end) if text[i].isspace()),
                default=end,
            )
            end = cut
        spans.append((start, end))
        start = end
    return tuple(spans)


# --- classification ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ClassificationRow:
    """One structured claim tied to its exact passage (or explicitly to none)."""

    kind: str
    field: str
    value: str
    status: str
    label: str
    locator: str | None
    quote: str | None
    passage_ordinal: int | None
    quote_in_passage: bool | None


@dataclass(frozen=True, slots=True)
class Classification:
    method: str
    confidence: str | None
    summary: str
    model_version: str | None
    prompt_version: str | None
    rows: tuple[ClassificationRow, ...]


_OBSERVATION_LABEL: Final = {"observed": "captured", "inferred": "inferred", "unknown": "unknown"}


def classification(data: bytes, meta: ContentMetadata, found: Sequence[Passage]) -> Classification:
    """Validate an optional classification; every evidence locator must name a passage."""
    code = ContractFailure.CLASSIFICATION_INVALID
    raw = _obj(load_json(data, failure=code), _CLASSIFICATION_KEYS, code)
    _require(raw["contract"] == "pdi-classification-v1", code)
    _require(
        (raw["drive_id"], raw["item_id"], raw["source_etag"], raw["source_sha256"])
        == (meta.drive_id, meta.item_id, meta.source_etag, meta.source_sha256),
        ContractFailure.OBJECT_MISMATCH,
    )
    method = raw["classification_method"]
    _require(method in ("content_llm", "path_fallback", "unresolved"), code)
    confidence = raw["confidence"]
    _require(confidence is None or confidence in ("high", "medium", "low"), code)
    primary = _text(raw["primary_role"], code, limit=MAX_SHORT)
    by_locator = {passage.locator: passage for passage in found}
    rows: list[ClassificationRow] = []

    def evidence(value: object) -> list[tuple[str, str]]:
        if not isinstance(value, list):
            raise ContractError(code)
        pairs: list[tuple[str, str]] = []
        for item in value:
            entry = _obj(item, frozenset({"locator", "quote"}), code)
            locator = _text(entry["locator"], code, limit=MAX_LOCATOR, minimum=1)
            quote = _text(entry["quote"], code, limit=MAX_TEXT, minimum=1)
            _require(locator in by_locator, ContractFailure.EVIDENCE_UNLOCATED)
            pairs.append((locator, quote))
        return pairs

    def add(kind: str, field: str, value: str, status: str, label: str, pairs: Any) -> None:  # noqa: ANN401
        if not pairs:
            rows.append(
                ClassificationRow(kind, field, value, status, label, None, None, None, None)
            )
        for locator, quote in pairs:
            passage = by_locator[locator]
            rows.append(
                ClassificationRow(
                    kind,
                    field,
                    value,
                    status,
                    label,
                    locator,
                    quote,
                    passage.ordinal,
                    quote in passage.text,
                )
            )

    primary_evidence = evidence(raw["primary_evidence"])
    # PLAT-08 "leave it unknown": a schema-valid `content_llm` role with no
    # evidence or no confidence is kept, labelled `unknown`, never refused.
    supported = method != "content_llm" or (bool(primary_evidence) and confidence is not None)
    role_label = "advisory" if supported else "unknown"
    add("primary_role", "primary_role", primary, role_label, role_label, primary_evidence)
    secondary = raw["secondary_roles"]
    _require(isinstance(secondary, list), code)
    for value in secondary:
        role = _obj(value, frozenset({"role", "evidence"}), code)
        pairs = evidence(role["evidence"])
        _require(len(pairs) >= 1, code)
        name = _text(role["role"], code, limit=MAX_SHORT)
        add("secondary_role", "secondary_role", name, "advisory", "advisory", pairs)
    observations = raw["observations"]
    _require(isinstance(observations, list), code)
    for value in observations:
        observation = _obj(value, frozenset({"field", "value", "status", "evidence"}), code)
        status = observation["status"]
        _require(status in _OBSERVATION_LABEL, code)
        add(
            "observation",
            _text(observation["field"], code, limit=MAX_SHORT),
            _text(observation["value"], code, limit=MAX_TEXT),
            status,
            _OBSERVATION_LABEL[status],
            evidence(observation["evidence"]),
        )
    _require(len(rows) <= MAX_CLASSIFICATION_ROWS, ContractFailure.CONTENT_TOO_LARGE)
    summary = raw["summary"]
    _require(isinstance(summary, str), code)
    _require(len(summary) <= MAX_SUMMARY, ContractFailure.FIELD_TOO_LONG)
    return Classification(
        method=method,
        confidence=confidence,
        summary=summary,
        model_version=_opt_text(raw["model_version"], code, limit=MAX_SHORT),
        prompt_version=_opt_text(raw["prompt_version"], code, limit=MAX_SHORT),
        rows=tuple(rows),
    )


# --- the fold ------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ObjectIdentity:
    """The exact source version an object was captured from."""

    drive_id: str
    item_id: str
    source_etag: str


class ObjectStatus(StrEnum):
    VALID = "valid"
    INVALIDATED = "invalidated"


@dataclass(frozen=True, slots=True)
class ObjectState:
    """The latest record of one object in its chain: who set it, and why."""

    status: ObjectStatus
    admission_id: str
    row_no: int
    reason: str | None


@dataclass(frozen=True, slots=True)
class ResolvedRow:
    """A delta row with its object resolved (`None`: a whole-version invalidation)."""

    row_no: int
    operation: str
    identity: ObjectIdentity
    version_key: str | None
    reason: str | None


def apply_delta(
    state: dict[str, ObjectState],
    identities: Mapping[str, ObjectIdentity],
    rows: Sequence[ResolvedRow],
    admission_id: str,
) -> set[str]:
    """Apply one generation's rows in order; returns the objects whose record changed.

    An upsert makes its object `valid`; an invalidation with an object makes that
    one `invalidated`, without one every known object of that exact source
    version. Objects no row names are untouched: a missing row is not a deletion.
    """
    touched: set[str] = set()
    for row in rows:
        if row.operation == "upsert":
            if row.version_key is None:
                raise ValueError("an upsert names its object")
            targets = [row.version_key]
            status = ObjectStatus.VALID
        else:
            targets = (
                [row.version_key]
                if row.version_key is not None
                else sorted(key for key in state if identities.get(key) == row.identity)
            )
            status = ObjectStatus.INVALIDATED
        for key in targets:
            state[key] = ObjectState(status, admission_id, row.row_no, row.reason)
            touched.add(key)
    return touched


def state_digest(state: Mapping[str, ObjectState]) -> str:
    """A canonical digest of a fold result (verifies a native checkpoint)."""
    return sha256_hex(
        canonical_json(
            [
                [key, value.status.value, value.admission_id, value.row_no, value.reason]
                for key, value in sorted(state.items())
            ]
        )
    )


# --- the chain -----------------------------------------------------------------------


def resolve_chain(
    target: str,
    predecessor_of: Callable[[str], str | None],
    *,
    head: str | None,
    admitted: Callable[[str], bool],
    max_depth: int,
) -> tuple[str, ...]:
    """The unadmitted generations from the active head to `target`, oldest first.

    `predecessor_of` reads one generation's declared predecessor. The walk stops
    at the head (or, with no head, at the first generation). A root while a head
    exists, or a predecessor that is admitted but is not the head, is a fork; a
    repeat is a cycle; more than `max_depth` generations is `chain_too_deep`.
    """
    chain = [target]
    seen = {target}
    current = target
    while True:
        predecessor = predecessor_of(current)
        if predecessor is None:
            _require(head is None, ContractFailure.CHAIN_FORK)
            break
        if predecessor == head:
            break
        _require(predecessor not in seen, ContractFailure.CHAIN_CYCLE)
        _require(not admitted(predecessor), ContractFailure.CHAIN_FORK)
        _require(len(chain) < max_depth, ContractFailure.CHAIN_TOO_DEEP)
        seen.add(predecessor)
        chain.append(predecessor)
        current = predecessor
    return tuple(reversed(chain))


def withholding(reason: str | None) -> str | None:
    """The item withholding a producer invalidation's `reason` names, if any.

    `WITHHOLDING_REASONS` (the delta schema's `reason` is free text): e.g.
    `access_revoked`, `access-revoked: sharing removed`, `Removed` and
    `deleted_confirmed` withhold; `re-extracted` does not.
    """
    if reason is None:
        return None
    token = reason.strip().lower().replace("-", "_").split(":", 1)[0].split(None, 1)
    return WITHHOLDING_REASONS.get(token[0]) if token else None

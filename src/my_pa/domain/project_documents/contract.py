"""PDI-PUB v1.0.0 as the native consumer validates it (WP-PDI-1, PDI-PLAT-02).

The normative reference is the contract package's `tools/build_and_validate.py`;
every rule here mirrors it, and nothing here repairs, normalizes or rewrites a
producer byte. The functions take bytes or parsed JSON and answer typed values or
raise `ContractError` with a closed `ContractFailure` code that never quotes a
value, a path or a row.

* **Identity.** `publication_id` is `idx_`/`enr_` plus the SHA-256 of the UTF-8
  canonical JSON (sorted keys, no whitespace, `ensure_ascii=False`, no
  non-finite numbers) of the project number, kind, registry SHA-256, the sorted
  artifact descriptors (`name`, `sha256`, `bytes`) and the sorted dependency ids.
* **Shapes.** `registry`, `pointer` and `envelope` check the exact key sets,
  types, enums and patterns of the contract's JSON Schemas (no additional
  property anywhere the schema forbids one), then the cross-identities: project
  number, folder code, My PA project id, registry revision and digest, the
  per-library drive ids and delta scopes, and the recomputed publication id.
* **Paths.** Every path a pointer or envelope names is compared for equality with
  the one path the contract allows there (`<KIND>/PUBLICATIONS/<id>/<name>`), so
  an absolute path, `..`, a backslash or an alternate root can never match.
  Artifact names come from a per-kind allowlist; a required artifact the envelope
  does not reference is `artifact_missing_required`, an unknown name is
  `artifact_unknown`.
* **TSV.** Decoded `utf-8-sig` (a BOM is accepted, never required), parsed by
  `csv` with `strict=True`, tab-delimited, the exact header in exact order; a
  ragged or short row is `tsv_malformed`. Logical rows are records, not lines.
* **Enrichment categories** are mutually exclusive, in the contract's
  precedence: orphaned status or item absent from the joined live files, then a
  blank or unequal eTag (`stale`), then `unresolved`, then `content_llm` with a
  usable type and legacy confidence (`current_content`) or `path_fallback`
  (`current_path_fallback`), every remaining row `invalid`. A duplicate item id
  or a blank one is not a category: it stops the generation.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Final

__all__ = [
    "CONTENT_CATEGORIES",
    "CONTENT_DELTA",
    "COUNT_KEYS",
    "ENRICHMENT_CATEGORIES",
    "ENRICHMENT_HEADER",
    "INDEX_HEADER",
    "ArtifactRef",
    "ContractError",
    "ContractFailure",
    "EnrichmentCategory",
    "EnrichmentRow",
    "Envelope",
    "IndexRow",
    "LibraryInventory",
    "LibraryScope",
    "Pointer",
    "PublicationKind",
    "Registry",
    "canonical_json",
    "classify_enrichment",
    "content_object_dir",
    "content_object_name",
    "enrichment_counts",
    "enrichment_rows",
    "envelope",
    "expected_artifacts",
    "index_rows",
    "item_segment",
    "load_json",
    "parse_utc",
    "pointer",
    "publication_id",
    "publication_prefix",
    "registry",
    "safe_relative_path",
    "sha256_hex",
    "validate_change_artifact",
]

#: The exact 18-column INDEX header (PDI-PUB section 5.1), in order.
INDEX_HEADER: Final = (
    "project",
    "library",
    "side",
    "site_url",
    "tree_path",
    "sharepoint_path",
    "item_type",
    "match_status",
    "sharepoint_item_id",
    "item_name",
    "web_url",
    "etag_or_version",
    "last_modified_utc",
    "last_modified_by",
    "size_bytes",
    "first_seen_utc",
    "last_changed_utc",
    "last_change_type",
)

#: The exact 12-column ENRICHMENT header (PDI-PUB section 5.2), in order.
ENRICHMENT_HEADER: Final = (
    "sharepoint_item_id",
    "source_etag",
    "doc_type",
    "csi_division",
    "vendor",
    "keywords",
    "summary",
    "confidence",
    "classification_method",
    "enrichment_status",
    "enriched_utc",
    "enrichment_version",
)

#: The library sides the contract's schemas name (registry requires Team and Shared).
LIBRARY_SIDES: Final = frozenset({"Team", "Shared", "Precon"})
REQUIRED_SIDES: Final = frozenset({"Team", "Shared"})

#: The per-library count names an envelope may declare (publication schema).
COUNT_KEYS: Final = frozenset(
    {
        "items",
        "files",
        "folders",
        "non_live",
        "rows",
        "current_content",
        "current_path_fallback",
        "unresolved",
        "stale",
        "orphaned_unmatched",
        "invalid",
        "duplicates",
        "files_without_row",
        "live_files",
    }
)

#: Envelope sizes this consumer reads; the contract's envelopes are a few KiB.
MAX_JSON_BYTES: Final = 1024 * 1024
LEGACY_CONFIDENCE: Final = frozenset({"high", "medium", "low"})
#: The catalog's text bounds (revision 02b6d8252972's CHECKs), enforced before
#: any row reaches the database: a longer field is `field_too_long`.
MAX_IDENTITY_CHARS: Final = 256
MAX_LAST_SYNC_CHARS: Final = 200
INDEX_FIELD_BOUNDS: Final = {
    "sharepoint_item_id": MAX_IDENTITY_CHARS,
    "match_status": 64,
    "tree_path": 8192,
    "sharepoint_path": 8192,
    "item_name": 2048,
    "web_url": 8192,
    "etag_or_version": 512,
    "last_modified_utc": 64,
    "last_modified_by": 512,
    "size_bytes": 32,
    "first_seen_utc": 64,
    "last_changed_utc": 64,
    "last_change_type": 64,
}
ENRICHMENT_FIELD_BOUNDS: Final = {
    "sharepoint_item_id": MAX_IDENTITY_CHARS,
    "source_etag": 512,
    "doc_type": 512,
    "csi_division": 512,
    "vendor": 2048,
    "keywords": 20000,
    "summary": 20000,
    "confidence": 64,
    "classification_method": 64,
    "enrichment_status": 64,
    "enriched_utc": 64,
    "enrichment_version": 64,
}
LIVE: Final = "LIVE"

_HEX64: Final = re.compile(r"[0-9a-f]{64}")
_PROJECT_NUMBER: Final = re.compile(r"[A-Z][0-9]{6}")
_FOLDER_CODE: Final = re.compile(r"[A-Z0-9]+")
_PROJECT_ID: Final = re.compile(r"prj_[A-Za-z0-9]{8,64}")
_PUBLICATION_ID: Final = re.compile(r"(idx|enr|cnt)_[0-9a-f]{64}")
_REVISION: Final = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
_SITE_URL: Final = re.compile(r"https://mosscm\.sharepoint\.com/.*", re.DOTALL)
_UTC: Final = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?Z")


class ContractFailure(StrEnum):
    """Why bytes are not an admissible generation. Closed; quotes no value."""

    JSON_INVALID = "json_invalid"
    REGISTRY_INVALID = "registry_invalid"
    REGISTRY_MISMATCH = "registry_mismatch"
    POINTER_INVALID = "pointer_invalid"
    ENVELOPE_INVALID = "envelope_invalid"
    IDENTITY_MISMATCH = "identity_mismatch"
    PUBLICATION_ID_MISMATCH = "publication_id_mismatch"
    SOURCE_STATE_INELIGIBLE = "source_state_ineligible"
    COVERAGE_UNSUPPORTED = "coverage_unsupported"
    LIBRARY_SCOPE_MISMATCH = "library_scope_mismatch"
    ARTIFACT_UNKNOWN = "artifact_unknown"
    ARTIFACT_MISSING_REQUIRED = "artifact_missing_required"
    ARTIFACT_UNSAFE = "artifact_unsafe"
    ARTIFACT_ABSENT = "artifact_absent"
    ARTIFACT_CORRUPT = "artifact_corrupt"
    ARTIFACT_MALFORMED = "artifact_malformed"
    ARTIFACT_TOO_LARGE = "artifact_too_large"
    HEADER_INVALID = "header_invalid"
    TSV_MALFORMED = "tsv_malformed"
    MANIFEST_MISMATCH = "manifest_mismatch"
    SCOPE_MISMATCH = "scope_mismatch"
    UNSAFE_INDEX_PATH = "unsafe_index_path"
    DUPLICATE_IDENTITY = "duplicate_identity"
    COUNT_MISMATCH = "count_mismatch"
    DEPENDENCY_INVALID = "dependency_invalid"
    DEPENDENCY_ABSENT = "dependency_absent"
    FIELD_TOO_LONG = "field_too_long"
    INVALID_FIELD = "invalid_field"
    # CONTENT (WP-PDI-2).
    DELTA_INVALID = "delta_invalid"
    METADATA_INVALID = "metadata_invalid"
    PASSAGE_INVALID = "passage_invalid"
    CLASSIFICATION_INVALID = "classification_invalid"
    VERSION_KEY_MISMATCH = "version_key_mismatch"
    PAYLOAD_MISMATCH = "payload_mismatch"
    OBJECT_MISMATCH = "object_mismatch"
    OBJECT_UNKNOWN = "object_unknown"
    ARTIFACT_UNREFERENCED = "artifact_unreferenced"
    GZIP_INVALID = "gzip_invalid"
    CONTENT_TOO_LARGE = "content_too_large"
    DUPLICATE_LOCATOR = "duplicate_locator"
    EVIDENCE_UNLOCATED = "evidence_unlocated"
    SOURCE_VERSION_UNKNOWN = "source_version_unknown"
    SOURCE_VERSION_CONFLICT = "source_version_conflict"
    CHAIN_FORK = "chain_fork"
    CHAIN_CYCLE = "chain_cycle"
    CHAIN_TOO_DEEP = "chain_too_deep"


class ContractError(ValueError):
    """A contract violation; `code` is the whole answer."""

    def __init__(self, code: ContractFailure) -> None:
        super().__init__(code.value)
        self.code = code


def _require(condition: bool, code: ContractFailure) -> None:
    if not condition:
        raise ContractError(code)


class PublicationKind(StrEnum):
    """The publication kinds this consumer admits (CONTENT since WP-PDI-2)."""

    INDEX = "index"
    ENRICHMENT = "enrichment"
    CONTENT = "content"


_PREFIX: Final = {
    PublicationKind.INDEX: "idx",
    PublicationKind.ENRICHMENT: "enr",
    PublicationKind.CONTENT: "cnt",
}


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_json(value: object) -> bytes:
    """The contract's canonical serialization (section 4)."""
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        _require(key not in result, ContractFailure.JSON_INVALID)
        result[key] = value
    return result


def _nonfinite(_: str) -> object:
    raise ContractError(ContractFailure.JSON_INVALID)


def _has_nul(value: object) -> bool:
    """Whether any string (key or value) in a parsed JSON document holds a NUL.

    Iterative, so a deeply nested document cannot exhaust the stack here.
    """
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            if "\x00" in item:
                return True
        elif isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return False


def load_json(data: bytes, *, failure: ContractFailure = ContractFailure.JSON_INVALID) -> object:
    """Strict JSON as the contract loads it: `utf-8-sig`, no duplicate key, no NaN.

    Nesting deep enough to exhaust the parser's recursion is `failure`, and so
    is a NUL in any string (PostgreSQL text and `jsonb` cannot hold one).
    """
    try:
        value = json.loads(
            data.decode("utf-8-sig"), object_pairs_hook=_unique_pairs, parse_constant=_nonfinite
        )
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ContractError(failure) from None
    _require(not _has_nul(value), failure)
    return value


def publication_id(
    project_number: str,
    kind: str,
    registry_sha256: str,
    artifacts: Sequence[Mapping[str, object]],
    dependencies: Sequence[str],
) -> str:
    """The deterministic generation id (section 4); `kind` is the contract's kind name."""
    prefix = {"index": "idx", "enrichment": "enr", "content": "cnt"}[kind]
    descriptors = sorted(
        ({key: artifact[key] for key in ("name", "sha256", "bytes")} for artifact in artifacts),
        key=lambda descriptor: str(descriptor["name"]),
    )
    identity = {
        "project_number": project_number,
        "kind": kind,
        "registry_sha256": registry_sha256,
        "artifacts": descriptors,
        "dependencies": sorted(dependencies),
    }
    return f"{prefix}_{sha256_hex(canonical_json(identity))}"


def publication_prefix(kind: PublicationKind, publication: str) -> str:
    """The project-relative folder of one generation: `<KIND>/PUBLICATIONS/<id>`."""
    return f"{kind.value.upper()}/PUBLICATIONS/{publication}"


def parse_utc(value: str) -> datetime:
    """An RFC 3339 UTC instant ending `Z` (the schemas' `date-time` with `Z$`)."""
    if not _UTC.fullmatch(value):
        raise ValueError("not a UTC instant")
    return datetime.fromisoformat(value[:-1]).replace(tzinfo=UTC)


# --- shape helpers -------------------------------------------------------------------


def _obj(
    value: object, required: frozenset[str], optional: frozenset[str], code: ContractFailure
) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ContractError(code)
    keys = set(value)
    _require(required <= keys <= required | optional, code)
    return value


def _str(value: object, code: ContractFailure, pattern: re.Pattern[str] | None = None) -> str:
    if not isinstance(value, str):
        raise ContractError(code)
    if pattern is not None:
        _require(pattern.fullmatch(value) is not None, code)
    return value


def _opt_str(
    value: object, code: ContractFailure, pattern: re.Pattern[str] | None = None
) -> str | None:
    return None if value is None else _str(value, code, pattern)


def _int(value: object, code: ContractFailure) -> int:
    if type(value) is not int or value < 0:  # bool is not an int here
        raise ContractError(code)
    return value


def _utc(value: object, code: ContractFailure) -> datetime:
    text = _str(value, code)
    try:
        return parse_utc(text)
    except ValueError:
        raise ContractError(code) from None


def _enum(value: object, allowed: frozenset[str], code: ContractFailure) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise ContractError(code)
    return value


def _str_list(value: object, code: ContractFailure, *, unique: bool = False) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        raise ContractError(code)
    if unique:
        _require(len(set(value)) == len(value), code)
    return tuple(value)


def safe_relative_path(value: str) -> bool:
    """A project-relative path with no root, backslash, empty, `.` or `..` segment."""
    return (
        bool(value)
        and not value.startswith("/")
        and "\\" not in value
        and all(part not in ("", ".", "..") for part in value.split("/"))
    )


# --- registry ------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LibraryScope:
    """One registered library side (registry schema)."""

    side: str
    prefix: str
    library: str
    site_url: str
    drive_id: str
    tsv_filename: str
    enrichment_filename: str
    delta_scope: str
    folder_path: str | None


@dataclass(frozen=True, slots=True)
class Registry:
    """A validated `pdi-registry-v1` document."""

    project_number: str
    folder_code: str
    my_pa_project_id: str
    registry_revision: str
    workspace_id: str
    project_root: str
    libraries: Mapping[str, LibraryScope]


_REGISTRY_KEYS: Final = frozenset(
    {
        "contract",
        "registry_revision",
        "project_number",
        "folder_code",
        "my_pa_project_id",
        "project_name",
        "source_project_name",
        "aliases",
        "workspace_id",
        "project_root",
        "source_index",
        "libraries",
        "source_registry_version",
        "content_publication_enabled",
    }
)
_LIBRARY_KEYS: Final = frozenset(
    {
        "prefix",
        "library",
        "site_url",
        "site_identifier",
        "drive_id",
        "tsv_filename",
        "delta_scope",
        "enrichment_filename",
    }
)
_LIBRARY_OPTIONAL: Final = frozenset({"folder_path", "folder_item_id"})


def _filename(value: object, code: ContractFailure) -> str:
    name = _str(value, code)
    _require(safe_relative_path(name) and "/" not in name, code)
    return name


def registry(data: bytes) -> Registry:
    """Parse and validate registry bytes against the registry schema."""
    code = ContractFailure.REGISTRY_INVALID
    raw = _obj(load_json(data, failure=code), _REGISTRY_KEYS, frozenset(), code)
    _require(raw["contract"] == "pdi-registry-v1", code)
    _require(raw["workspace_id"] == "mcp", code)
    _require(raw["content_publication_enabled"] is False, code)
    _str(raw["project_name"], code)
    _str(raw["source_project_name"], code)
    _str(raw["source_registry_version"], code)
    aliases = _str_list(raw["aliases"], code, unique=True)
    _require(len(aliases) >= 1, code)
    _obj(raw["source_index"], frozenset({"drive_id", "folder_path"}), frozenset(), code)
    _str(raw["source_index"]["drive_id"], code)
    _str(raw["source_index"]["folder_path"], code)
    root = _str(raw["project_root"], code)
    _require(safe_relative_path(root), code)
    libraries_raw = raw["libraries"]
    _require(isinstance(libraries_raw, dict), code)
    _require(REQUIRED_SIDES <= set(libraries_raw) <= LIBRARY_SIDES, code)
    libraries: dict[str, LibraryScope] = {}
    for side, value in sorted(libraries_raw.items()):
        lib = _obj(value, _LIBRARY_KEYS, _LIBRARY_OPTIONAL, code)
        for key in ("prefix", "library", "site_identifier", "drive_id"):
            _require(bool(_str(lib[key], code)), code)
        if "folder_item_id" in lib:
            _str(lib["folder_item_id"], code)
        delta = _enum(lib["delta_scope"], frozenset({"root", "folder"}), code)
        folder = _opt_str(lib.get("folder_path"), code)
        _require(delta == "root" or (folder is not None and folder.strip("/") != ""), code)
        libraries[side] = LibraryScope(
            side=side,
            prefix=lib["prefix"],
            library=lib["library"],
            site_url=_str(lib["site_url"], code, _SITE_URL),
            drive_id=lib["drive_id"],
            tsv_filename=_filename(lib["tsv_filename"], code),
            enrichment_filename=_filename(lib["enrichment_filename"], code),
            delta_scope=delta,
            folder_path=folder,
        )
    drives = [lib.drive_id for lib in libraries.values()]
    _require(len(set(drives)) == len(drives), code)
    return Registry(
        project_number=_str(raw["project_number"], code, _PROJECT_NUMBER),
        folder_code=_str(raw["folder_code"], code, _FOLDER_CODE),
        my_pa_project_id=_str(raw["my_pa_project_id"], code, _PROJECT_ID),
        registry_revision=_str(raw["registry_revision"], code, _REVISION),
        workspace_id="mcp",
        project_root=root,
        libraries=libraries,
    )


# --- pointer -------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Pointer:
    """A validated `pdi-current-pointer-v1` document."""

    kind: PublicationKind
    publication_id: str
    publication_path: str
    publication_sha256: str
    committed_utc: datetime
    source_observed_utc: datetime
    previous_publication_id: str | None


_POINTER_KEYS: Final = frozenset(
    {
        "contract",
        "kind",
        "project_number",
        "folder_code",
        "my_pa_project_id",
        "publication_id",
        "publication_path",
        "publication_sha256",
        "committed_utc",
        "source_observed_utc",
        "previous_publication_id",
    }
)


def _identity(raw: Mapping[str, object], reg: Registry, code: ContractFailure) -> None:
    _str(raw["project_number"], code, _PROJECT_NUMBER)
    _str(raw["folder_code"], code, _FOLDER_CODE)
    _str(raw["my_pa_project_id"], code, _PROJECT_ID)
    _require(
        (raw["project_number"], raw["folder_code"], raw["my_pa_project_id"])
        == (reg.project_number, reg.folder_code, reg.my_pa_project_id),
        ContractFailure.IDENTITY_MISMATCH,
    )


def pointer(data: bytes, kind: PublicationKind, reg: Registry) -> Pointer:
    """Parse and validate a current pointer of `kind` for the registered project."""
    code = ContractFailure.POINTER_INVALID
    raw = _obj(load_json(data, failure=code), _POINTER_KEYS, frozenset(), code)
    _require(raw["contract"] == "pdi-current-pointer-v1", code)
    _require(raw["kind"] == kind.value, ContractFailure.IDENTITY_MISMATCH)
    _identity(raw, reg, code)
    publication = _str(raw["publication_id"], code, _PUBLICATION_ID)
    _require(publication.startswith(_PREFIX[kind] + "_"), ContractFailure.IDENTITY_MISMATCH)
    path = _str(raw["publication_path"], code)
    _require(path == f"{publication_prefix(kind, publication)}/publication.json", code)
    previous = _opt_str(raw["previous_publication_id"], code, _PUBLICATION_ID)
    _require(
        previous is None or previous.startswith(_PREFIX[kind] + "_"),
        ContractFailure.IDENTITY_MISMATCH,
    )
    return Pointer(
        kind=kind,
        publication_id=publication,
        publication_path=path,
        publication_sha256=_str(raw["publication_sha256"], code, _HEX64),
        committed_utc=_utc(raw["committed_utc"], code),
        source_observed_utc=_utc(raw["source_observed_utc"], code),
        previous_publication_id=previous,
    )


# --- CONTENT object names (PDI-PUB section 4 and 5.3) ------------------------------

#: The delta's logical name; it lives in its publication folder.
CONTENT_DELTA: Final = "content-delta.jsonl"
#: The files one content object folder may hold.
CONTENT_OBJECT_FILES: Final = frozenset(
    {"metadata.json", "passages.jsonl.gz", "classification.json"}
)
_CONTENT_LIBRARIES: Final = "LIBRARIES/"
#: An item id used verbatim as its path segment: a safe ASCII identifier that
#: cannot be mistaken for the escaped form (`i_` + SHA-256).
_SAFE_SEGMENT: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_VERSION_KEY: Final = re.compile(r"v_[0-9a-f]{64}")
_OBJECT_NAME: Final = re.compile(
    r"LIBRARIES/(Team|Shared|Precon)/(i_[0-9a-f]{64}|[A-Za-z0-9][A-Za-z0-9_-]{0,127})/"
    r"(v_[0-9a-f]{64})/(metadata\.json|passages\.jsonl\.gz|classification\.json)"
)


def item_segment(item_id: str) -> str:
    """The item's path segment: the id itself when a safe ASCII identifier, else `i_`+SHA-256.

    An id that already starts `i_` is always escaped, so the two forms never collide.
    """
    if _SAFE_SEGMENT.fullmatch(item_id) and not item_id.startswith("i_"):
        return item_id
    return "i_" + sha256_hex(item_id.encode("utf-8"))


def content_object_dir(side: str, item_id: str, version_key: str) -> str:
    """The logical folder of one content object: `LIBRARIES/<side>/<item-segment>/<version_key>`."""
    return f"LIBRARIES/{side}/{item_segment(item_id)}/{version_key}"


def content_object_name(name: str) -> tuple[str, str, str, str] | None:
    """`(side, segment, version_key, file)` of a well-formed object logical name, else `None`."""
    match = _OBJECT_NAME.fullmatch(name)
    if match is None:
        return None
    side, segment, version_key, file = match.groups()
    return side, segment, version_key, file


def _content_artifacts(
    value: object, prefix: str, reg: Registry, code: ContractFailure
) -> tuple[ArtifactRef, ...]:
    """A CONTENT envelope's artifacts: the delta in its folder, objects under `CONTENT/`.

    Logical names are exact: `content-delta.jsonl`, or
    `LIBRARIES/<side>/<item-segment>/<version_key>/<file>` of a registered side;
    `path` is the publication folder plus the delta's name, or `CONTENT/` plus an
    object's name. Anything else is `artifact_unknown` or `artifact_unsafe`.
    """
    if not isinstance(value, list) or not value:
        raise ContractError(code)
    keys = frozenset({"name", "path", "bytes", "sha256", "rows"})
    refs: list[ArtifactRef] = []
    names: set[str] = set()
    for item in value:
        raw = _obj(item, keys, frozenset(), code)
        name = _str(raw["name"], code)
        path = _str(raw["path"], code)
        _require(len(name) >= 1 and len(path) >= 1, code)
        ref = ArtifactRef(
            name=name,
            path=path,
            bytes=_int(raw["bytes"], code),
            sha256=_str(raw["sha256"], code, _HEX64),
            rows=None if raw["rows"] is None else _int(raw["rows"], code),
        )
        _require(name not in names, ContractFailure.ARTIFACT_UNSAFE)
        names.add(name)
        if name == CONTENT_DELTA:
            _require(path == f"{prefix}/{name}", ContractFailure.ARTIFACT_UNSAFE)
        elif name.startswith(_CONTENT_LIBRARIES):
            parsed = content_object_name(name)
            if parsed is None:
                raise ContractError(ContractFailure.ARTIFACT_UNSAFE)
            _require(parsed[0] in reg.libraries, ContractFailure.LIBRARY_SCOPE_MISMATCH)
            _require(path == f"CONTENT/{name}", ContractFailure.ARTIFACT_UNSAFE)
        else:
            _require(
                "/" not in name and "\\" not in name and name not in (".", ".."),
                ContractFailure.ARTIFACT_UNSAFE,
            )
            _require(path == f"{prefix}/{name}", ContractFailure.ARTIFACT_UNSAFE)
        refs.append(ref)
    return tuple(refs)


# --- envelope ------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ArtifactRef:
    """One payload an envelope binds: logical name, project-relative path, length, digest."""

    name: str
    path: str
    bytes: int
    sha256: str
    rows: int | None


@dataclass(frozen=True, slots=True)
class Envelope:
    """A validated `pdi-publication-v1` envelope bound to its registry."""

    kind: PublicationKind
    publication_id: str
    registry_revision: str
    registry_sha256: str
    created_utc: datetime
    source_observed_utc: datetime
    producer: Mapping[str, str | None]
    source_state: str
    source_manifest_sha256: str | None
    source_last_sync_et: str | None
    coverage_state: str
    libraries: Mapping[str, Mapping[str, object]]
    artifacts: tuple[ArtifactRef, ...]
    dependencies: tuple[str, ...]
    warnings: tuple[str, ...]
    coverage_notes: tuple[str, ...]

    def artifact(self, name: str) -> ArtifactRef | None:
        return next((a for a in self.artifacts if a.name == name), None)


_ENVELOPE_KEYS: Final = frozenset(
    {
        "contract",
        "kind",
        "publication_id",
        "project_number",
        "folder_code",
        "my_pa_project_id",
        "registry_revision",
        "registry_sha256",
        "created_utc",
        "source_observed_utc",
        "producer",
        "source",
        "coverage_state",
        "libraries",
        "artifacts",
        "dependencies",
        "warnings",
        "coverage_notes",
    }
)
_ENVELOPE_LIBRARY_KEYS: Final = frozenset(
    {
        "drive_id",
        "delta_scope",
        "sync_state",
        "last_success_utc",
        "item_index_sha256",
        "coverage_state",
        "counts",
    }
)
_COVERAGE: Final = frozenset({"complete_snapshot", "partial_snapshot", "incremental_delta"})
_SOURCE_STATES: Final = frozenset(
    {"verified_sharepoint_publication", "legacy_observed", "failed", "unknown"}
)
#: Source states a generation may be admitted from (reference `verify_generation`).
ELIGIBLE_SOURCE_STATES: Final = frozenset({"verified_sharepoint_publication", "legacy_observed"})
_SYNC_STATES: Final = frozenset({"verified_success", "failed", "unknown_legacy", "not_observed"})

#: Artifact names besides the per-library TSVs: (required, optional) per kind.
_INDEX_EXTRA_REQUIRED: Final = frozenset({"manifest.json"})
_INDEX_OPTIONAL: Final = frozenset({"changes-latest.json", "changes-history.jsonl", "README.md"})
_ENRICHMENT_OPTIONAL: Final = frozenset({"enrichment-manifest.json"})


def expected_artifacts(
    kind: PublicationKind, reg: Registry
) -> tuple[frozenset[str], frozenset[str]]:
    """The (required, optional) artifact names of a generation of `kind` (allowlist).

    For CONTENT the fixed names are only the delta; every object payload name is
    checked by shape (`content_object_name`) when the envelope is parsed.
    """
    if kind is PublicationKind.CONTENT:
        return frozenset({CONTENT_DELTA}), frozenset()
    if kind is PublicationKind.INDEX:
        required = {lib.tsv_filename for lib in reg.libraries.values()} | _INDEX_EXTRA_REQUIRED
        return frozenset(required), _INDEX_OPTIONAL
    return frozenset(
        lib.enrichment_filename for lib in reg.libraries.values()
    ), _ENRICHMENT_OPTIONAL


def _artifacts(value: object, prefix: str, code: ContractFailure) -> tuple[ArtifactRef, ...]:
    if not isinstance(value, list) or not value:
        raise ContractError(code)
    keys = frozenset({"name", "path", "bytes", "sha256", "rows"})
    refs: list[ArtifactRef] = []
    for item in value:
        raw = _obj(item, keys, frozenset(), code)
        name = _str(raw["name"], code)
        _require(len(name) >= 1, code)
        path = _str(raw["path"], code)
        _require(len(path) >= 1, code)
        refs.append(
            ArtifactRef(
                name=name,
                path=path,
                bytes=_int(raw["bytes"], code),
                sha256=_str(raw["sha256"], code, _HEX64),
                rows=None if raw["rows"] is None else _int(raw["rows"], code),
            )
        )
    names: set[str] = set()
    for ref in refs:
        _require(
            ref.name not in names
            and "/" not in ref.name
            and "\\" not in ref.name
            and ref.name not in (".", "..", "registry.json", "publication.json"),
            ContractFailure.ARTIFACT_UNSAFE,
        )
        names.add(ref.name)
        _require(ref.path == f"{prefix}/{ref.name}", ContractFailure.ARTIFACT_UNSAFE)
    return tuple(refs)


def envelope(
    data: bytes,
    kind: PublicationKind,
    reg: Registry,
    registry_sha256: str,
    *,
    expected_publication_id: str,
) -> Envelope:
    """Parse and validate a generation envelope (schema, identity, id, allowlist)."""
    code = ContractFailure.ENVELOPE_INVALID
    raw = _obj(load_json(data, failure=code), _ENVELOPE_KEYS, frozenset(), code)
    _require(raw["contract"] == "pdi-publication-v1", code)
    _enum(raw["kind"], frozenset({"index", "enrichment", "content"}), code)
    _require(raw["kind"] == kind.value, ContractFailure.IDENTITY_MISMATCH)
    publication = _str(raw["publication_id"], code, _PUBLICATION_ID)
    _require(publication == expected_publication_id, ContractFailure.IDENTITY_MISMATCH)
    _identity(raw, reg, code)
    revision = _str(raw["registry_revision"], code)
    digest = _str(raw["registry_sha256"], code, _HEX64)
    _require(
        revision == reg.registry_revision and digest == registry_sha256,
        ContractFailure.REGISTRY_MISMATCH,
    )
    producer = _obj(
        raw["producer"], frozenset({"name", "version", "run_reference"}), frozenset(), code
    )
    _str(producer["name"], code)
    _opt_str(producer["version"], code)
    _opt_str(producer["run_reference"], code)
    source = _obj(
        raw["source"],
        frozenset({"state", "manifest_sha256", "last_sync_et", "observation_basis"}),
        frozenset(),
        code,
    )
    source_state = _enum(source["state"], _SOURCE_STATES, code)
    manifest_sha = _opt_str(source["manifest_sha256"], code, _HEX64)
    last_sync = _opt_str(source["last_sync_et"], code)
    _require(last_sync is None or len(last_sync) <= MAX_LAST_SYNC_CHARS, code)
    _str(source["observation_basis"], code)
    coverage = _enum(raw["coverage_state"], _COVERAGE, code)
    libraries = raw["libraries"]
    _require(isinstance(libraries, dict) and len(libraries) >= 1, code)
    _require(set(libraries) <= LIBRARY_SIDES, code)
    for value in libraries.values():
        lib = _obj(value, _ENVELOPE_LIBRARY_KEYS, frozenset(), code)
        _str(lib["drive_id"], code)
        _enum(lib["delta_scope"], frozenset({"root", "folder"}), code)
        _enum(lib["sync_state"], _SYNC_STATES, code)
        if lib["last_success_utc"] is not None:
            _utc(lib["last_success_utc"], code)
        _opt_str(lib["item_index_sha256"], code, _HEX64)
        _enum(lib["coverage_state"], _COVERAGE, code)
        counts = lib["counts"]
        _require(isinstance(counts, dict) and set(counts) <= COUNT_KEYS, code)
        for count in counts.values():
            _int(count, code)
    prefix = publication_prefix(kind, publication)
    if kind is PublicationKind.CONTENT:
        artifacts = _content_artifacts(raw["artifacts"], prefix, reg, code)
    else:
        artifacts = _artifacts(raw["artifacts"], prefix, code)
    dependencies = _str_list(raw["dependencies"], code, unique=True)
    for dependency in dependencies:
        _str(dependency, code, _PUBLICATION_ID)
    warnings = _str_list(raw["warnings"], code)
    notes = _str_list(raw["coverage_notes"], code)
    created = _utc(raw["created_utc"], code)
    observed = _utc(raw["source_observed_utc"], code)

    # Reference `verify_generation`, in its order. A CONTENT generation is an
    # incremental delta over the libraries it touches (PDI-PUB section 5.3).
    _require(source_state in ELIGIBLE_SOURCE_STATES, ContractFailure.SOURCE_STATE_INELIGIBLE)
    if kind is PublicationKind.CONTENT:
        _require(coverage == "incremental_delta", ContractFailure.COVERAGE_UNSUPPORTED)
        _require(set(libraries) <= set(reg.libraries), ContractFailure.LIBRARY_SCOPE_MISMATCH)
    else:
        _require(coverage == "complete_snapshot", ContractFailure.COVERAGE_UNSUPPORTED)
        _require(set(libraries) == set(reg.libraries), ContractFailure.LIBRARY_SCOPE_MISMATCH)
    for side in libraries:
        scope = reg.libraries[side]
        declared = libraries[side]
        _require(
            declared["drive_id"] == scope.drive_id and declared["delta_scope"] == scope.delta_scope,
            ContractFailure.LIBRARY_SCOPE_MISMATCH,
        )
    recomputed = publication_id(
        reg.project_number,
        kind.value,
        digest,
        [{"name": a.name, "sha256": a.sha256, "bytes": a.bytes} for a in artifacts],
        dependencies,
    )
    _require(recomputed == publication, ContractFailure.PUBLICATION_ID_MISMATCH)
    required, optional = expected_artifacts(kind, reg)
    names = {artifact.name for artifact in artifacts}
    if kind is PublicationKind.CONTENT:
        names = {name for name in names if not name.startswith(_CONTENT_LIBRARIES)}
    _require(names <= required | optional, ContractFailure.ARTIFACT_UNKNOWN)
    _require(required <= names, ContractFailure.ARTIFACT_MISSING_REQUIRED)
    if kind is PublicationKind.INDEX:
        _require(not dependencies, ContractFailure.DEPENDENCY_INVALID)
    elif kind is PublicationKind.CONTENT:
        # Exactly the capture INDEX, plus the prior content head (none for the first).
        indexes = [d for d in dependencies if d.startswith("idx_")]
        contents = [d for d in dependencies if d.startswith("cnt_")]
        _require(
            len(indexes) == 1 and len(contents) <= 1 and len(dependencies) == 1 + len(contents),
            ContractFailure.DEPENDENCY_INVALID,
        )
    else:
        _require(
            len(dependencies) == 1 and dependencies[0].startswith("idx_"),
            ContractFailure.DEPENDENCY_INVALID,
        )
    return Envelope(
        kind=kind,
        publication_id=publication,
        registry_revision=revision,
        registry_sha256=digest,
        created_utc=created,
        source_observed_utc=observed,
        producer={
            "name": producer["name"],
            "version": producer["version"],
            "run_reference": producer["run_reference"],
        },
        source_state=source_state,
        source_manifest_sha256=manifest_sha,
        source_last_sync_et=last_sync,
        coverage_state=coverage,
        libraries={side: dict(value) for side, value in libraries.items()},
        artifacts=artifacts,
        dependencies=dependencies,
        warnings=warnings,
        coverage_notes=notes,
    )


# --- TSV -----------------------------------------------------------------------------


def _tsv(data: bytes, header: tuple[str, ...]) -> list[dict[str, str]]:
    """The contract's `tsv()`: exact header, strict quoting, no ragged record."""
    try:
        text = data.decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(text, newline=""), delimiter="\t", strict=True)
        fieldnames = reader.fieldnames
        _require(
            fieldnames is not None and tuple(fieldnames) == header, ContractFailure.HEADER_INVALID
        )
        rows = list(reader)
    except (UnicodeDecodeError, csv.Error):
        raise ContractError(ContractFailure.TSV_MALFORMED) from None
    for row in rows:
        _require(
            None not in row and all(value is not None for value in row.values()),
            ContractFailure.TSV_MALFORMED,
        )
        _require(not any("\x00" in value for value in row.values()), ContractFailure.INVALID_FIELD)
    return rows


def _bounded(record: Mapping[str, str], bounds: Mapping[str, int]) -> None:
    """Every bounded field within the catalog's CHECK (`field_too_long`)."""
    _require(
        all(len(record[name]) <= limit for name, limit in bounds.items()),
        ContractFailure.FIELD_TOO_LONG,
    )


@dataclass(frozen=True, slots=True)
class IndexRow:
    """One INDEX record as published, bound to its registered drive."""

    side: str
    drive_id: str
    row_no: int
    item_id: str
    item_kind: str
    match_status: str
    tree_path: str
    sharepoint_path: str
    item_name: str
    web_url: str
    source_etag: str
    last_modified_utc: str
    last_modified_by: str
    size_bytes: str
    first_seen_utc: str
    last_changed_utc: str
    last_change_type: str

    @property
    def live_file(self) -> bool:
        return self.item_kind == "file" and self.match_status == LIVE


@dataclass(frozen=True, slots=True)
class LibraryInventory:
    """One library's parsed INDEX TSV and its contract counts."""

    rows: tuple[IndexRow, ...]
    counts: Mapping[str, int] = field(default_factory=dict)

    def live_files(self) -> dict[str, str]:
        """`item_id -> eTag` of the live files (the enrichment join set)."""
        return {row.item_id: row.source_etag for row in self.rows if row.live_file}


def index_rows(
    data: bytes, scope: LibraryScope, project_number: str, manifest_entry: object
) -> LibraryInventory:
    """Validate one library TSV against the registry and the source manifest (`index_rows`)."""
    entry = manifest_entry
    if not isinstance(entry, dict):
        raise ContractError(ContractFailure.MANIFEST_MISMATCH)
    _require(
        entry.get("sha256") == sha256_hex(data)
        and entry.get("tsv") == scope.tsv_filename
        and entry.get("delta_scope") == scope.delta_scope,
        ContractFailure.MANIFEST_MISMATCH,
    )
    records = _tsv(data, INDEX_HEADER)
    ids: set[str] = set()
    paths: set[str] = set()
    counts = {"items": len(records), "files": 0, "folders": 0, "non_live": 0, "live_files": 0}
    rows: list[IndexRow] = []
    folder = (scope.folder_path or "").strip("/")
    _require(1 <= len(scope.drive_id) <= MAX_IDENTITY_CHARS, ContractFailure.FIELD_TOO_LONG)
    for number, record in enumerate(records, start=1):
        _bounded(record, INDEX_FIELD_BOUNDS)
        _require(
            record["project"] == project_number
            and record["side"] == scope.side
            and record["library"] == scope.library
            and record["site_url"] == scope.site_url,
            ContractFailure.SCOPE_MISMATCH,
        )
        item_id = record["sharepoint_item_id"]
        path = record["tree_path"]
        _require(bool(item_id.strip()) and bool(path.strip()), ContractFailure.DUPLICATE_IDENTITY)
        _require(item_id not in ids and path not in paths, ContractFailure.DUPLICATE_IDENTITY)
        _require(safe_relative_path(path), ContractFailure.UNSAFE_INDEX_PATH)
        if scope.delta_scope == "folder":
            source = record["sharepoint_path"].strip("/")
            _require(
                (path == folder or path.startswith(folder + "/"))
                and (source == folder or source.startswith(folder + "/")),
                ContractFailure.SCOPE_MISMATCH,
            )
        ids.add(item_id)
        paths.add(path)
        kind = record["item_type"]
        _require(kind in ("file", "folder"), ContractFailure.SCOPE_MISMATCH)
        counts["files" if kind == "file" else "folders"] += 1
        if record["match_status"] != LIVE:
            counts["non_live"] += 1
        elif kind == "file":
            counts["live_files"] += 1
        rows.append(
            IndexRow(
                side=scope.side,
                drive_id=scope.drive_id,
                row_no=number,
                item_id=item_id,
                item_kind=kind,
                match_status=record["match_status"],
                tree_path=path,
                sharepoint_path=record["sharepoint_path"],
                item_name=record["item_name"],
                web_url=record["web_url"],
                source_etag=record["etag_or_version"],
                last_modified_utc=record["last_modified_utc"],
                last_modified_by=record["last_modified_by"],
                size_bytes=record["size_bytes"],
                first_seen_utc=record["first_seen_utc"],
                last_changed_utc=record["last_changed_utc"],
                last_change_type=record["last_change_type"],
            )
        )
    for key in ("items", "files", "folders"):
        _require(
            type(entry.get(key)) is int and entry[key] == counts[key],
            ContractFailure.COUNT_MISMATCH,
        )
    return LibraryInventory(rows=tuple(rows), counts=counts)


def validate_change_artifact(name: str, data: bytes) -> int:
    """The logical count of an optional INDEX change artifact (the builder's checks)."""
    code = ContractFailure.ARTIFACT_MALFORMED

    def record(value: object) -> bool:
        return (
            isinstance(value, dict)
            and value.get("schema_version") == 2
            and isinstance(value.get("file_changes"), list)
            and isinstance(value.get("folder_changes"), list)
        )

    if name == "changes-latest.json":
        latest = load_json(data, failure=code)
        if not record(latest) or not isinstance(latest, dict):
            raise ContractError(code)
        return len(latest["file_changes"]) + len(latest["folder_changes"])
    history = [load_json(line, failure=code) for line in data.splitlines() if line.strip()]
    _require(all(record(item) for item in history), code)
    return len(history)


# --- enrichment ----------------------------------------------------------------------


class EnrichmentCategory(StrEnum):
    """The contract's mutually exclusive enrichment categories (section 5.2)."""

    CURRENT_CONTENT = "current_content"
    CURRENT_PATH_FALLBACK = "current_path_fallback"
    UNRESOLVED = "unresolved"
    STALE = "stale"
    ORPHANED_UNMATCHED = "orphaned_unmatched"
    INVALID = "invalid"


#: Category names in the contract's count order.
ENRICHMENT_CATEGORIES: Final = tuple(category.value for category in EnrichmentCategory)
#: The only categories that may feed current search or context.
CONTENT_CATEGORIES: Final = frozenset(
    {EnrichmentCategory.CURRENT_CONTENT, EnrichmentCategory.CURRENT_PATH_FALLBACK}
)


@dataclass(frozen=True, slots=True)
class EnrichmentRow:
    """One ENRICHMENT record as published (all 12 fields raw), bound to its drive."""

    side: str
    drive_id: str
    row_no: int
    item_id: str
    source_etag: str
    doc_type: str
    csi_division: str
    vendor: str
    keywords: str
    summary: str
    confidence: str
    classification_method: str
    enrichment_status: str
    enriched_utc: str
    enrichment_version: str


def classify_enrichment(row: EnrichmentRow, live_files: Mapping[str, str]) -> EnrichmentCategory:
    """The contract's precedence, against `item_id -> eTag` of one library's live files."""
    if row.enrichment_status == "orphaned" or row.item_id not in live_files:
        return EnrichmentCategory.ORPHANED_UNMATCHED
    if not row.source_etag or row.source_etag != live_files[row.item_id]:
        return EnrichmentCategory.STALE
    if row.enrichment_status == "unresolved" and row.classification_method == "unresolved":
        return EnrichmentCategory.UNRESOLVED
    if row.enrichment_status == "enriched" and row.doc_type.strip().lower() not in ("", "unknown"):
        if row.classification_method == "content_llm" and row.confidence in LEGACY_CONFIDENCE:
            return EnrichmentCategory.CURRENT_CONTENT
        if row.classification_method == "path_fallback":
            return EnrichmentCategory.CURRENT_PATH_FALLBACK
    return EnrichmentCategory.INVALID


def enrichment_rows(data: bytes, scope: LibraryScope) -> tuple[EnrichmentRow, ...]:
    """Parse one library's ENRICHMENT TSV; a blank or duplicate item id stops the generation."""
    records = _tsv(data, ENRICHMENT_HEADER)
    seen: set[str] = set()
    rows: list[EnrichmentRow] = []
    _require(1 <= len(scope.drive_id) <= MAX_IDENTITY_CHARS, ContractFailure.FIELD_TOO_LONG)
    for number, record in enumerate(records, start=1):
        _bounded(record, ENRICHMENT_FIELD_BOUNDS)
        item_id = record["sharepoint_item_id"]
        _require(bool(item_id.strip()) and item_id not in seen, ContractFailure.DUPLICATE_IDENTITY)
        seen.add(item_id)
        rows.append(
            EnrichmentRow(
                side=scope.side,
                drive_id=scope.drive_id,
                row_no=number,
                item_id=item_id,
                source_etag=record["source_etag"],
                doc_type=record["doc_type"],
                csi_division=record["csi_division"],
                vendor=record["vendor"],
                keywords=record["keywords"],
                summary=record["summary"],
                confidence=record["confidence"],
                classification_method=record["classification_method"],
                enrichment_status=record["enrichment_status"],
                enriched_utc=record["enriched_utc"],
                enrichment_version=record["enrichment_version"],
            )
        )
    return tuple(rows)


def enrichment_counts(
    rows: Sequence[EnrichmentRow], live_files: Mapping[str, str]
) -> tuple[tuple[EnrichmentCategory, ...], dict[str, int]]:
    """Each row's category and the contract's per-library counts (they reconcile to rows)."""
    categories = tuple(classify_enrichment(row, live_files) for row in rows)
    counts = dict.fromkeys(ENRICHMENT_CATEGORIES, 0)
    for category in categories:
        counts[category.value] += 1
    counts["duplicates"] = 0
    counts["rows"] = len(rows)
    counts["live_files"] = len(live_files)
    counts["files_without_row"] = len(set(live_files) - {row.item_id for row in rows})
    return categories, counts

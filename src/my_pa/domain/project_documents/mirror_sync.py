"""NAS mirror registration rules, sync receipts and source-to-mirror binding (WP-PDI-9).

PDI-PLAT-19 and PDI-PLAT-20, the pure half. The application
(`application.project_document_mirror`) observes the mirror through the files
workspace store and persists; everything that decides lives here:

* **Exclusions** (`DEFAULT_EXCLUSIONS`, `excluded`). A registered root stores its
  own name patterns (registration is data); these are the defaults the operator
  CLI registers. A pattern matches any path component, so an excluded directory
  is never descended into. The files store already omits its reserved names
  (`.my-pa`, `@eaDir`, `#recycle`, `#snapshot`) and names no request could spell.
* **Collision-aware path keys** (`path_key`). Original paths are kept exactly;
  they are compared only through this key: each component NFC-normalized, the
  rclone "full-width" substitutes of characters a filesystem refuses mapped
  back to ASCII, then case-folded. Two different originals with one key are a
  collision, never a match (`ambiguous`).
* **Receipts** (`parse_receipt`). The `mypa-onedrive-sync-receipt-v1` JSONL the
  sync writes per library after a successful copy: a `{"header": {...}}` line,
  then one row per file. A receipt is accepted only when complete: UTF-8,
  newline-terminated, the header's `listed_files` equal to its rows, every row
  path a safe relative path, no duplicate path.
* **Binding** (`decide`, `reconcile`). A `verified` binding needs both: the
  active INDEX eTag equals the receipt eTag for the mapped path, and the
  QuickXorHash of the stable local bytes equals the receipt's `local_hash`
  (algorithm 5). A local file token (`fv1_`) is never compared with an eTag,
  and no eTag is derived from bytes, path, size or mtime. The OneDrive
  `resource_id` is not a Graph item id and is not used for identity.

* **Native roots** (WP-NIX-1, `RootKind.NATIVE`, `native_drive_id`). A directory of
  the owner's NAS corpus registered for My PA's own index with no SharePoint
  registry, receipt or INDEX: it is listed, observed and hashed exactly like a
  library mirror, and its hashed files feed native extraction and
  classification, but it is never reconciled against an INDEX, so it carries no
  binding. Its drive id is derived from the workspace and directory (`nas_`).

The receipt eTag `{GUID},N` is compared with the INDEX eTag only for equality,
and -- when they differ but name the same GUID -- by its version number, to
tell `source_ahead` from `mirror_ahead`.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from fnmatch import fnmatchcase
from typing import Final

from my_pa.domain.project_documents.mirror import BindingStatus
from my_pa.domain.project_documents.quickxorhash import QUICKXOR_ALGORITHM_ID

__all__ = [
    "BINDING_METHOD",
    "DEFAULT_EXCLUSIONS",
    "NATIVE_SIDE",
    "POLICY_VERSION",
    "RECEIPT_LATEST",
    "RECEIPT_VERSION",
    "Decision",
    "LocalFile",
    "LocalState",
    "MirrorRoot",
    "Receipt",
    "ReceiptError",
    "ReceiptRow",
    "Reconciliation",
    "RootKind",
    "RootRecord",
    "RootState",
    "SourceItem",
    "decide",
    "excluded",
    "library_relative",
    "native_drive_id",
    "parse_etag",
    "parse_receipt",
    "path_key",
    "reconcile",
    "safe_relative",
]

#: The registration policy this code implements (stored on every root).
POLICY_VERSION: Final = "pdi-mirror-v1"
#: The only receipt format accepted.
RECEIPT_VERSION: Final = "mypa-onedrive-sync-receipt-v1"
#: The receipt file the sync rewrites after every successful library run.
RECEIPT_LATEST: Final = "latest.jsonl"
#: How a verified binding was proved.
BINDING_METHOD: Final = "receipt_etag_and_quickxorhash_v1"

#: The default exclusions: generated INDEX/ENRICHMENT output, the sync's own
#: receipts and deletion holding area, office/editor lock and temp files, rclone
#: partial uploads, and desktop metadata. OneDrive cloud-only placeholders do
#: not reach the NAS: rclone copies materialized bytes only.
DEFAULT_EXCLUSIONS: Final[tuple[str, ...]] = (
    "_MossAIc",
    "_mypa_sync_receipts",
    "_mypa_deleted",
    "~$*",
    ".~lock*",
    "*.tmp",
    "*.partial",
    ".DS_Store",
    "._*",
    "Icon\r",
    "desktop.ini",
    "Thumbs.db",
)

MAX_RECEIPT_ROWS: Final = 1_000_000
MAX_PATH_CHARS: Final = 4096

#: rclone's encoding of characters a filesystem refuses (its "full-width"
#: replacements), mapped back for comparison only.
_RCLONE_SUBSTITUTES: Final = str.maketrans(
    {
        chr(0xFF02): '"',
        chr(0xFF0A): "*",
        chr(0xFF1A): ":",
        chr(0xFF1C): "<",
        chr(0xFF1E): ">",
        chr(0xFF1F): "?",
        chr(0xFF3C): "\\",
        chr(0xFF5C): "|",
    }
)
_ETAG: Final = re.compile(r'^"?\{?([0-9A-Fa-f-]{36})\}?,([0-9]+)"?$')
_CONTROL: Final = re.compile(r"[\x00-\x1f\x7f]")


class RootKind(StrEnum):
    """What a registered root is (WP-NIX-1)."""

    #: A SharePoint library mirror bound to the project's registry and INDEX.
    SHAREPOINT = "sharepoint"
    #: A directory of the owner's NAS corpus, indexed by My PA alone.
    NATIVE = "native"


#: The library side every native root carries (a SharePoint root is Team/Shared/Precon).
NATIVE_SIDE: Final = "Native"


def native_drive_id(workspace_id: str, library_root: str) -> str:
    """The stable synthetic drive id of a native root (`nas_` + 32 hex of its location)."""
    digest = hashlib.sha256(f"{workspace_id}\x00{library_root}".encode()).hexdigest()
    return f"nas_{digest[:32]}"


class LocalState(StrEnum):
    """What the mirror observation knows of one local file."""

    #: Listed; its bytes not yet hashed (unsettled, or waiting for budget).
    SEEN = "seen"
    #: Hashed from stable bytes (pre/post version identical).
    HASHED = "hashed"
    #: Changed while it was read: retried on a later pass, never promoted.
    UNSTABLE = "unstable"
    #: Not a readable regular file (link, hard link, special, too large).
    UNSUPPORTED = "unsupported"


@dataclass(frozen=True, slots=True)
class MirrorRoot:
    """One registered library mirror root (the registration row's decisive fields)."""

    drive_id: str
    library_side: str
    workspace_id: str
    #: Workspace-relative directory holding the library's mirrored files.
    library_root: str
    #: The INDEX `tree_path` prefix the mirror does not have ("" for a whole library).
    source_prefix: str
    exclusions: tuple[str, ...] = DEFAULT_EXCLUSIONS


@dataclass(frozen=True, slots=True)
class RootRecord:
    """One registration row (`project_document_mirror_roots`)."""

    project_id: str
    drive_id: str
    library_side: str
    library_name: str
    workspace_id: str
    #: The project's mirror directory in the workspace (e.g. `.../SharePoint`).
    mirror_root: str
    #: The library's directory under `mirror_root`.
    library_subroot: str
    #: The library's receipt directory under `mirror_root`.
    receipt_dir: str
    source_prefix: str
    exclusions: tuple[str, ...]
    policy_version: str
    enabled: bool
    registry_sha256: str
    registered_at: datetime | None = None
    updated_at: datetime | None = None
    disabled_at: datetime | None = None
    #: WP-NIX-1: a native root has no registry (`registry_sha256` ""), receipt
    #: (`receipt_dir` ""), source prefix or binding; its `mirror_root` may be ""
    #: (a top-level workspace directory).
    kind: RootKind = RootKind.SHAREPOINT

    @property
    def native(self) -> bool:
        return self.kind is RootKind.NATIVE

    @property
    def library_root(self) -> str:
        if not self.mirror_root:
            return self.library_subroot
        return f"{self.mirror_root}/{self.library_subroot}"

    @property
    def receipt_path(self) -> str:
        return f"{self.mirror_root}/{self.receipt_dir}/{RECEIPT_LATEST}"

    @property
    def root(self) -> MirrorRoot:
        return MirrorRoot(
            drive_id=self.drive_id,
            library_side=self.library_side,
            workspace_id=self.workspace_id,
            library_root=self.library_root,
            source_prefix=self.source_prefix,
            exclusions=self.exclusions,
        )


@dataclass(frozen=True, slots=True)
class RootState:
    """One root's durable pass state (`project_document_mirror_root_states`)."""

    receipt_state: str = "absent"
    receipt_code: str | None = None
    #: The file token of the receipt last read (accepted or not): never re-read unchanged.
    receipt_version: str | None = None
    #: The digest of the last *accepted* receipt; its rows are the current evidence.
    receipt_sha256: str | None = None
    receipt_generated_utc: datetime | None = None
    receipt_listed: int | None = None
    receipt_matched: int | None = None
    receipt_prefix_dropped: int | None = None
    receipt_observed_at: datetime | None = None
    enumeration_complete: bool = False
    local_files: int = 0
    local_unmapped: int = 0
    local_pending_hash: int = 0
    prefix_evidence: Mapping[str, object] = field(default_factory=dict)
    counts: Mapping[str, int] = field(default_factory=dict)
    reconciled_index_admission_id: str | None = None
    last_pass_at: datetime | None = None
    last_reconciled_at: datetime | None = None
    failure_code: str | None = None


@dataclass(frozen=True, slots=True)
class SourceItem:
    """One live file of the active INDEX on the root's drive."""

    drive_id: str
    item_id: str
    tree_path: str
    source_etag: str
    last_modified_utc: str
    index_admission_id: str


@dataclass(frozen=True, slots=True)
class LocalFile:
    """The latest observation of one mirrored file."""

    #: Exact workspace-relative path.
    path: str
    version: str
    size: int
    state: LocalState
    quickxorhash: str | None = None
    sha256: str | None = None
    observed_at: datetime | None = None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class ReceiptRow:
    path: str
    binding: str
    etag: str | None = None
    local_hash: str | None = None
    hash_algorithm: int | None = None
    local_size: int | None = None


@dataclass(frozen=True, slots=True)
class Receipt:
    generated_utc: datetime
    listed_files: int
    matched_files: int
    path_prefix_dropped: int | None
    rows: tuple[ReceiptRow, ...]


class ReceiptError(Exception):
    """A receipt that is not complete and valid; `code` is a closed code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class Decision:
    """One source item's binding decision."""

    drive_id: str
    item_id: str
    status: BindingStatus
    reason: str
    source_etag: str
    source_path: str
    index_admission_id: str
    mirror_path: str | None = None
    local_version: str | None = None
    sha256: str | None = None
    quickxorhash: str | None = None
    receipt_etag: str | None = None
    receipt_hash: str | None = None


@dataclass(frozen=True, slots=True)
class Reconciliation:
    """One root's decisions and the counts that are not per item."""

    decisions: tuple[Decision, ...]
    local_files: int
    local_unmapped: int
    local_pending_hash: int
    prefix_evidence: Mapping[str, object] = field(default_factory=dict)


# --- paths ---------------------------------------------------------------------


def safe_relative(path: object) -> bool:
    """A non-empty relative path: no leading `/`, no empty, `.` or `..` part, no control."""
    if not isinstance(path, str) or not path or len(path) > MAX_PATH_CHARS:
        return False
    if path.startswith("/") or "\\" in path or _CONTROL.search(path):
        return False
    return all(part not in ("", ".", "..") for part in path.split("/"))


def path_key(path: str) -> str:
    """The comparison key of a relative path (module docstring): NFC, rclone map, casefold."""
    return "/".join(
        unicodedata.normalize("NFC", part).translate(_RCLONE_SUBSTITUTES).casefold()
        for part in path.split("/")
    )


def excluded(path: str, patterns: Iterable[str]) -> bool:
    """Whether any component of `path` matches an exclusion pattern (case-sensitive glob)."""
    names = path.split("/")
    return any(fnmatchcase(name, pattern) for pattern in patterns for name in names)


def library_relative(root: MirrorRoot, workspace_path: str) -> str | None:
    """`workspace_path` relative to the root's library directory, or `None` outside it."""
    prefix = root.library_root + "/"
    if not workspace_path.startswith(prefix):
        return None
    return workspace_path[len(prefix) :]


def _source_relative(root: MirrorRoot, tree_path: str) -> str | None:
    """`tree_path` without the registered prefix, compared component by component.

    Each component is compared by `path_key` (NFC, rclone map, case fold) and
    exactly that many components are dropped: never a character count, which
    differs between an NFC prefix and an NFD path.
    """
    wanted = [part for part in root.source_prefix.split("/") if part]
    if not wanted:
        return tree_path
    parts = tree_path.split("/")
    if len(parts) <= len(wanted):
        return None
    if any(path_key(a) != path_key(b) for a, b in zip(parts, wanted, strict=False)):
        return None
    return "/".join(parts[len(wanted) :])


def parse_etag(etag: str | None) -> tuple[str, int] | None:
    """`(GUID lower-case, version)` of a SharePoint `{GUID},N` eTag, else `None`."""
    if etag is None:
        return None
    match = _ETAG.match(etag.strip())
    if match is None:
        return None
    return match.group(1).lower(), int(match.group(2))


def _instant(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


# --- receipts ------------------------------------------------------------------


def _int_or_none(value: object, code: str) -> int | None:
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise ReceiptError(code)
    return value


def parse_receipt(data: bytes) -> Receipt:
    """Validate a complete `mypa-onedrive-sync-receipt-v1` receipt (module docstring)."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ReceiptError("receipt_not_utf8") from None
    if not text.endswith("\n"):
        raise ReceiptError("receipt_incomplete")
    lines = text[:-1].split("\n")
    try:
        first = json.loads(lines[0])
    except (ValueError, RecursionError):
        raise ReceiptError("receipt_header_invalid") from None
    header = first.get("header") if isinstance(first, dict) else None
    if not isinstance(header, dict) or header.get("receipt_version") != RECEIPT_VERSION:
        raise ReceiptError("receipt_version_unsupported")
    generated = (
        _instant(header.get("generated_utc"))
        if isinstance(header.get("generated_utc"), str)
        else None
    )
    if generated is None:
        raise ReceiptError("receipt_header_invalid")
    listed = _int_or_none(header.get("listed_files"), "receipt_header_invalid")
    matched = _int_or_none(header.get("matched_files"), "receipt_header_invalid")
    dropped = _int_or_none(header.get("path_prefix_dropped"), "receipt_header_invalid")
    rows_text = lines[1:]
    if listed is None or listed != len(rows_text) or listed > MAX_RECEIPT_ROWS:
        raise ReceiptError("receipt_incomplete")
    rows: list[ReceiptRow] = []
    seen: set[str] = set()
    for line in rows_text:
        try:
            raw = json.loads(line)
        except (ValueError, RecursionError):
            raise ReceiptError("receipt_row_invalid") from None
        if not isinstance(raw, dict):
            raise ReceiptError("receipt_row_invalid")
        path = raw.get("path")
        binding = raw.get("binding")
        if not safe_relative(path) or binding not in ("matched", "ambiguous", "unmatched"):
            raise ReceiptError("receipt_row_invalid")
        if not isinstance(path, str) or path in seen:
            raise ReceiptError("receipt_duplicate_path")
        seen.add(path)
        etag = raw.get("etag")
        local_hash = raw.get("local_hash")
        algorithm = raw.get("local_hash_algorithm")
        size = raw.get("local_size")
        if binding == "matched" and (not isinstance(etag, str) or not etag):
            raise ReceiptError("receipt_row_invalid")
        rows.append(
            ReceiptRow(
                path=path,
                binding=binding,
                etag=etag if isinstance(etag, str) and etag else None,
                local_hash=local_hash if isinstance(local_hash, str) and local_hash else None,
                hash_algorithm=algorithm if type(algorithm) is int else None,
                local_size=size if type(size) is int else None,
            )
        )
    return Receipt(
        generated_utc=generated,
        listed_files=listed,
        matched_files=matched or 0,
        path_prefix_dropped=dropped,
        rows=tuple(rows),
    )


# --- binding -------------------------------------------------------------------


def decide(
    source: SourceItem,
    *,
    locals_: Sequence[LocalFile],
    rows: Sequence[ReceiptRow],
    receipt_generated_utc: datetime | None,
    duplicate_sources: bool,
    in_scope: bool = True,
) -> Decision:
    """The binding of one source item (rules in the module docstring and `BindingStatus`)."""

    def out(status: BindingStatus, reason: str, **fields: object) -> Decision:
        return Decision(
            drive_id=source.drive_id,
            item_id=source.item_id,
            status=status,
            reason=reason,
            source_etag=source.source_etag,
            source_path=source.tree_path,
            index_admission_id=source.index_admission_id,
            **fields,  # type: ignore[arg-type]
        )

    if not in_scope:
        return out(BindingStatus.UNSUPPORTED, "outside_registered_scope")
    if duplicate_sources:
        return out(BindingStatus.AMBIGUOUS, "duplicate_source_paths")
    if len(locals_) > 1:
        return out(BindingStatus.AMBIGUOUS, "duplicate_local_paths")
    if len(rows) > 1:
        return out(BindingStatus.AMBIGUOUS, "duplicate_receipt_paths")
    row = rows[0] if rows else None
    if not locals_:
        if receipt_generated_utc is None:
            return out(BindingStatus.PENDING_SYNC, "no_receipt")
        if row is not None:
            return out(BindingStatus.MISSING_LOCAL, "receipt_lists_path")
        modified = _instant(source.last_modified_utc)
        if modified is not None and receipt_generated_utc >= modified:
            return out(BindingStatus.MISSING_LOCAL, "not_mirrored")
        return out(BindingStatus.PENDING_SYNC, "not_yet_synced")
    local = locals_[0]
    seen = {"mirror_path": local.path}
    if local.state is LocalState.UNSUPPORTED:
        return out(BindingStatus.UNSUPPORTED, local.reason or "unsupported_entry", **seen)
    if local.state is not LocalState.HASHED or local.quickxorhash is None:
        return out(BindingStatus.PENDING_SYNC, "awaiting_stable_hash", **seen)
    observed = {
        **seen,
        "local_version": local.version,
        "sha256": local.sha256,
        "quickxorhash": local.quickxorhash,
    }
    if receipt_generated_utc is None:
        return out(BindingStatus.CANDIDATE, "no_receipt", **observed)
    if row is None:
        return out(BindingStatus.CANDIDATE, "receipt_row_missing", **observed)
    if row.binding != "matched":
        return out(BindingStatus.CANDIDATE, f"receipt_{row.binding}", **observed)
    evidence = {**observed, "receipt_etag": row.etag, "receipt_hash": row.local_hash}
    if row.hash_algorithm != QUICKXOR_ALGORITHM_ID or row.local_hash is None:
        return out(BindingStatus.UNSUPPORTED, "receipt_hash_unsupported", **evidence)
    same_bytes = local.quickxorhash == row.local_hash
    if row.etag == source.source_etag:
        if same_bytes:
            return out(BindingStatus.VERIFIED, BINDING_METHOD, **evidence)
        if row.local_size is not None and row.local_size != local.size:
            # The receipt describes bytes of another length than the mirror holds:
            # the copy on the NAS is behind (or ahead of) what the client synced.
            return out(BindingStatus.STALE, "receipt_newer_than_local", **evidence)
        return out(BindingStatus.CONFLICT, "same_etag_other_bytes", **evidence)
    wanted = parse_etag(source.source_etag)
    held = parse_etag(row.etag)
    if wanted is not None and held is not None and wanted[0] != held[0]:
        return out(BindingStatus.CONFLICT, "other_item_at_path", **evidence)
    if not same_bytes:
        return out(BindingStatus.STALE, "receipt_not_local_bytes", **evidence)
    if wanted is None or held is None:
        return out(BindingStatus.STALE, "etag_order_unknown", **evidence)
    if held[1] < wanted[1]:
        return out(BindingStatus.SOURCE_AHEAD, "index_newer_than_mirror", **evidence)
    if held[1] > wanted[1]:
        return out(BindingStatus.MIRROR_AHEAD, "mirror_newer_than_index", **evidence)
    return out(BindingStatus.CONFLICT, "etag_text_differs", **evidence)


def _prefix_evidence(
    root: MirrorRoot, sources: Sequence[SourceItem], receipt: Receipt | None
) -> dict[str, object]:
    """What the receipt says the INDEX path prefix is (matched rows joined by exact eTag)."""
    evidence: dict[str, object] = {
        "registered_prefix_segments": len([p for p in root.source_prefix.split("/") if p]),
        "receipt_prefix_dropped": None if receipt is None else receipt.path_prefix_dropped,
        "agreeing": 0,
        "disagreeing": 0,
        "suggested_prefix_segments": None,
    }
    if receipt is None:
        return evidence
    by_etag = {source.source_etag: source for source in sources}
    registered = path_key(root.source_prefix.strip("/"))
    found: Counter[str] = Counter()
    for row in receipt.rows:
        source = by_etag.get(row.etag or "") if row.binding == "matched" else None
        if source is None:
            continue
        tree, rel = path_key(source.tree_path), path_key(row.path)
        if tree == rel:
            found[""] += 1
        elif tree.endswith("/" + rel):
            found[tree[: -(len(rel) + 1)]] += 1
        else:
            found["\x00mismatch"] += 1
    evidence["agreeing"] = found.get(registered, 0)
    evidence["disagreeing"] = sum(found.values()) - found.get(registered, 0)
    if found:
        best = found.most_common(1)[0][0]
        if best != "\x00mismatch":
            evidence["suggested_prefix_segments"] = len([p for p in best.split("/") if p])
    return evidence


def reconcile(
    root: MirrorRoot,
    *,
    sources: Sequence[SourceItem],
    observations: Sequence[LocalFile],
    receipt: Receipt | None,
) -> Reconciliation:
    """Every source item's decision for one root, from one complete observation of it."""
    local_by_key: dict[str, list[LocalFile]] = defaultdict(list)
    for local in observations:
        relative = library_relative(root, local.path)
        if relative is not None:
            local_by_key[path_key(relative)].append(local)
    rows_by_key: dict[str, list[ReceiptRow]] = defaultdict(list)
    for row in receipt.rows if receipt is not None else ():
        if not excluded(row.path, root.exclusions):
            rows_by_key[path_key(row.path)].append(row)
    keyed: list[tuple[SourceItem, str | None]] = []
    source_keys: Counter[str] = Counter()
    for source in sources:
        relative = _source_relative(root, source.tree_path)
        key = None if relative is None else path_key(relative)
        keyed.append((source, key))
        if key is not None:
            source_keys[key] += 1
    generated = None if receipt is None else receipt.generated_utc
    decisions = []
    for source, key in keyed:
        if key is None:
            decisions.append(
                decide(
                    source,
                    locals_=(),
                    rows=(),
                    receipt_generated_utc=generated,
                    duplicate_sources=False,
                    in_scope=False,
                )
            )
            continue
        decisions.append(
            decide(
                source,
                locals_=local_by_key.get(key, ()),
                rows=rows_by_key.get(key, ()),
                receipt_generated_utc=generated,
                duplicate_sources=source_keys[key] > 1,
            )
        )
    unmapped = sum(len(found) for key, found in local_by_key.items() if key not in source_keys)
    pending = sum(
        1 for local in observations if local.state in (LocalState.SEEN, LocalState.UNSTABLE)
    )
    return Reconciliation(
        decisions=tuple(decisions),
        local_files=len(observations),
        local_unmapped=unmapped,
        local_pending_hash=pending,
        prefix_evidence=_prefix_evidence(root, sources, receipt),
    )

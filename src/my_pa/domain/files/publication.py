"""Native file publications: the pure WP1 contract, unregistered (BWFP-S02-WP1).

Nothing composes this module into a capability, route, grant or table. It holds
what a server and a client must compute identically -- the canonical inventory
and its digest, the request-key window, settlement precedence -- and the
non-displacing replacement strategy a publication-bound store call carries (R04).

The contract text, schemas, tables and vectors are in
`tests/contract/files_publication/` (start at its README.md).
Refusals name a field, a code and an entry index, never a value.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.files.errors import FilesArgumentError, FilesDomainError, FilesRefusal
from my_pa.domain.files.paths import WorkspacePath, parse_path
from my_pa.domain.files.versions import EntryKind, parse_version_token
from my_pa.domain.files.vocabulary import MAX_PATH_BYTES, MAX_UPLOAD_BYTES, MAX_WRITE_TEXT_BYTES

__all__ = [
    "CURSOR_TTL_SECONDS",
    "KEY_FIRST_ADMISSION_SECONDS",
    "KEY_FUTURE_TOLERANCE_SECONDS",
    "MAX_FILES",
    "MAX_GENERATIONS",
    "MAX_ITEM_ID_CHARACTERS",
    "MAX_MANIFEST_BYTES",
    "MAX_PARENTS",
    "MAX_STAGE_ITEMS",
    "MAX_STAGE_METADATA_BYTES",
    "MAX_STAGE_TEXT_BYTES",
    "MAX_TOTAL_BYTES",
    "RECEIPT_RETENTION_SECONDS",
    "SCHEMA_VERSION",
    "Aggregate",
    "ExternalChangeDisplaced",
    "Inventory",
    "KeyDecision",
    "PublicationBinding",
    "PublicationRefusal",
    "PublicationSupport",
    "ReplacementStrategy",
    "StrategyRefusal",
    "UncertainInstall",
    "attempt_preimage_id",
    "attempt_upload_id",
    "canonical_bytes",
    "decide_request_key",
    "displaced_version_id",
    "parse_inventory",
    "settle",
]

SCHEMA_VERSION: Final = 1
MAX_FILES: Final = 256
MAX_PARENTS: Final = 256
#: The canonical (RFC 8785) UTF-8 manifest, not the escaped request around it.
#: R01 proposed 256 KiB, but a 262,092-byte manifest of two-byte characters is
#: 765,149 bytes as an `ensure_ascii` request, past `MAX_REQUEST_BYTES` (762,288),
#: so the transport would refuse it before this bound could be named. 252 KiB
#: is reachable in every encoding with 4,096 bytes left for framing (as T13).
MAX_MANIFEST_BYTES: Final = 252 * 1024
#: Ticket generations per item: bounds the issuance ledger, never the data.
MAX_GENERATIONS: Final = 64
MAX_ITEM_ID_CHARACTERS: Final = 64
MAX_STAGE_ITEMS: Final = 32
MAX_STAGE_TEXT_BYTES: Final = MAX_WRITE_TEXT_BYTES
MAX_STAGE_METADATA_BYTES: Final = 64 * 1024
MAX_TOTAL_BYTES: Final = MAX_UPLOAD_BYTES
KEY_FUTURE_TOLERANCE_SECONDS: Final = 300
KEY_FIRST_ADMISSION_SECONDS: Final = 24 * 3600
RECEIPT_RETENTION_SECONDS: Final = 30 * 24 * 3600
CURSOR_TTL_SECONDS: Final = 300

_ITEM_ID: Final = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_WORKSPACE_ID: Final = re.compile(r"\A[a-z][a-z0-9_]{0,63}\Z")
_SHA256: Final = re.compile(r"\A[0-9a-f]{64}\Z")
_REQUEST_KEY: Final = re.compile(r"\Afpk1_([0-9]{10})_[0-9a-f]{32}\Z")
_BEGIN_FIELDS: Final = frozenset(
    {"workspace_id", "destination_root", "schema_version", "request_key", "entries"}
)
_ENTRY_FIELDS: Final = frozenset({"item_id", "relative_path", "byte_length", "sha256", "intent"})
_ENTRY_OPTIONAL: Final = frozenset({"expected_version"})


class PublicationRefusal(FilesDomainError):  # noqa: N818 - contract vocabulary
    """A whole-request refusal: a closed lower-case code, a field and an entry index."""

    def __init__(self, field: str, code: str, index: int | None = None) -> None:
        super().__init__(field, code)
        self.index = index


# --- the replacement strategy (R04) ---------------------------------------------------


class ReplacementStrategy(StrEnum):
    """How a publication-bound item may reach its destination name.

    Closed on purpose: a displacement-first replacement has no member, so it
    cannot be asked for, stored or defaulted to.
    """

    #: Replace only: hard-link the observed inode into `versions`, exchange the
    #: staged object into the name in one call (or, without an exchange, in two
    #: renames that do not overwrite), then examine what came out. Only on a
    #: mount whose store can do one of them (`PublicationSupport`).
    PRESERVE_BY_LINK = "preserve_by_link_v1"
    #: Create only: a first name, never over an existing entry.
    CREATE_EXCLUSIVE = "create_exclusive_v1"


class StrategyRefusal(FilesDomainError):  # noqa: N818 - contract vocabulary
    """R04's terminal item refusal, raised before any mutation of the target.

    Not a `FilesReason`: that set is the single-file contract's and stays closed.
    `cause` is a closed internal token for the attempt journal, never public.
    """

    CODE: Final = "UNSUPPORTED_REPLACEMENT_STRATEGY"

    def __init__(self, cause: str) -> None:
        super().__init__("replacement_strategy", self.CODE)
        self.cause = cause


class ExternalChangeDisplaced(FilesDomainError):  # noqa: N818 - contract vocabulary
    """A replacement installed, but what it took out of the name was another writer's.

    Owner decision 2026-12-22 (replacing coordinator decision 1 of WP1 R02): a
    writer outside the product that changes the name between the store's last
    re-check and its exchange is not put back. Its object is kept, unedited and
    single-named, as the history version `displaced_version_id` (its token
    `displaced_version`); the observed
    object is kept as `preimage_version_id`; the publication's object holds the
    name, as `installed_version`. Nothing is lost and nothing is credited as
    applied: the item settles `conflict` with code `EXTERNAL_CHANGE_DISPLACED`.

    `displaced_kind` says what was kept: `file`, `directory`, or `other` for a
    symlink, FIFO, socket or device. `displaced_readable` is whether it is a file
    with no other name: bytes reachable through another hard link can still
    change, and are never read out. An object other than the preimage is a version
    with its own history row only then; otherwise it is kept under that id for an
    operator and only reported. The preimage always has its row.

    `preimage_version` and `preimage_size` describe the preimage as kept, which
    an in-place edit inside the window changes. `preimage_readable` is false when
    it has another name, or could not be examined and is described as first
    observed. `cleanup_complete` is false when a sync, an unlink or that
    examination failed after the exchange. A caller with no pending
    change to hold these (a direct worker) must store the id and kind itself.
    """

    CODE: Final = "EXTERNAL_CHANGE_DISPLACED"

    def __init__(
        self,
        *,
        preimage_version_id: str,
        displaced_version_id: str,
        displaced_version: str,
        displaced_size: int,
        displaced_kind: EntryKind,
        displaced_readable: bool,
        preimage_version: str,
        preimage_size: int,
        preimage_readable: bool,
        cleanup_complete: bool,
        installed_version: str | None,
    ) -> None:
        super().__init__("path", self.CODE)
        self.preimage_version_id = preimage_version_id
        self.displaced_version_id = displaced_version_id
        self.displaced_version = displaced_version
        self.displaced_size = displaced_size
        self.displaced_kind = displaced_kind
        self.displaced_readable = displaced_readable
        self.preimage_version = preimage_version
        self.preimage_size = preimage_size
        self.preimage_readable = preimage_readable
        self.cleanup_complete = cleanup_complete
        self.installed_version = installed_version


class UncertainInstall(FilesDomainError):  # noqa: N818 - contract vocabulary
    """The name was changed and the outcome is not proven; never a refusal (R03).

    `UNVERIFIED`: this attempt's object was installed, but no observation of it
    at the path was made, so no version is given (another writer's object is
    never described instead). `INDETERMINATE`: the attempt could not prove what
    the name holds; every object it took out of the name is kept. `kept_names`
    are then the entries of `versions` that may hold it, for an operator.

    A replacement is uncertain only once its exchange was attempted, so its
    preimage was linked and verified first: `preimage_version_id` names it, and
    `preimage_version`, `preimage_size` and `preimage_readable` describe it as
    `ExternalChangeDisplaced` does. A failure before that is an ordinary refusal.
    A create has no preimage, and all four are `None`.
    """

    UNVERIFIED: Final = "INSTALLED_VERSION_UNVERIFIED"
    INDETERMINATE: Final = "INDETERMINATE"

    def __init__(
        self,
        code: str,
        *,
        preimage_version_id: str | None = None,
        preimage_version: str | None = None,
        preimage_size: int | None = None,
        preimage_readable: bool | None = None,
        kept_names: tuple[str, ...] = (),
    ) -> None:
        super().__init__("path", code)
        self.preimage_version_id = preimage_version_id
        self.preimage_version = preimage_version
        self.preimage_size = preimage_size
        self.preimage_readable = preimage_readable
        self.kept_names = kept_names


@dataclass(frozen=True, slots=True)
class PublicationSupport:
    """What one mounted root can enforce now, asked with private files; never stored.

    `create_exclusive` and `conditional_replace` are `None` where the caller's
    mount is read-only and only the apply mount can answer. `conditional_replace`
    is whether hard links can be made, and names exchanged or at least renamed
    without overwriting (owner decisions 2026-12-22 and 2026-12-26).
    """

    create_exclusive: bool | None
    conditional_replace: bool | None = False


def attempt_preimage_id(attempt_id: str) -> str:
    """The version id one attempt preserves the replaced file under.

    Known before the store is called, so whoever settles a dead worker's attempt
    can find what it left. The attempt's own suffix is random and names nothing.
    """
    return f"{IdKind.FILE_VERSION.value}_{attempt_id.rpartition('_')[2]}"


def attempt_upload_id(attempt_id: str) -> str:
    """The staging id of the copy an approved apply makes on the target's own volume.

    Known before the copy is made, as `attempt_preimage_id` is and for the same reason.
    """
    return f"{IdKind.FILE_UPLOAD.value}_{attempt_id.rpartition('_')[2]}"


def displaced_version_id(preimage_version_id: str) -> str:
    """The version id beside `preimage_version_id` for another writer's object."""
    digest = hashlib.sha256(preimage_version_id.encode()).hexdigest()
    return f"{IdKind.FILE_VERSION.value}_{digest[:32]}"


@dataclass(frozen=True, slots=True)
class PublicationBinding:
    """What makes one store call publication-bound; its presence selects the guard.

    `replacement_strategy` is untyped because it is read back from a stored
    record: `None` or an unknown value is refused, never defaulted.
    """

    publication_id: str
    item_id: str
    attempt_id: str
    replacement_strategy: object

    def require(self, *, replace: bool) -> None:
        """Refuse a missing, unknown or intent-mismatched strategy.

        Asked at begin, at each attempt, by the operator before it copies and by
        the store before it resolves the target. Whether the mount can carry out
        a replacement is the store's to answer, before it touches the target
        (`StrategyRefusal("exchange_unsupported")`, `"link_unsupported"`).
        """
        value = self.replacement_strategy
        if value is None:
            raise StrategyRefusal("strategy_missing")
        if not isinstance(value, str) or value not in {item.value for item in ReplacementStrategy}:
            raise StrategyRefusal("strategy_unknown")
        wanted = (
            ReplacementStrategy.PRESERVE_BY_LINK
            if replace
            else ReplacementStrategy.CREATE_EXCLUSIVE
        )
        if value != wanted.value:
            raise StrategyRefusal("strategy_mismatch")

    def as_arguments(self) -> dict[str, object]:
        """The record form, inside a pending change's digest-bound `arguments`."""
        return {
            "publication_id": self.publication_id,
            "item_id": self.item_id,
            "attempt_id": self.attempt_id,
            "replacement_strategy": self.replacement_strategy,
        }

    @classmethod
    def from_arguments(cls, value: object) -> PublicationBinding:
        """The binding a record holds; a malformed one still binds, and is refused.

        Never answers "not publication-bound": the staged object's own origin
        decides that, so a damaged or absent binding cannot become a standalone write.
        """
        if not isinstance(value, Mapping):
            return cls("", "", "", None)
        return cls(
            publication_id=str(value.get("publication_id", "")),
            item_id=str(value.get("item_id", "")),
            attempt_id=str(value.get("attempt_id", "")),
            replacement_strategy=value.get("replacement_strategy"),
        )


# --- the canonical inventory --------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Inventory:
    """A validated begin request: its canonical bytes, digest and counts."""

    request_key: str
    canonical: bytes
    manifest_sha256: str
    files: int
    total_bytes: int
    parents: tuple[str, ...]


def canonical_bytes(document: Mapping[str, object]) -> bytes:
    """RFC 8785 for this contract's documents: ASCII member names, bounded integers.

    Within those two bounds `json.dumps` is JCS: code-point member order equals
    UTF-16 order for ASCII names, integers below 2**53 print identically, and
    both escape only the quote, the backslash and C0 controls (short forms, else `\\u00xx`).
    """
    return json.dumps(
        document, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def _fields(
    value: object, required: frozenset[str], optional: frozenset[str], index: int | None
) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise PublicationRefusal("entries" if index is not None else "request", "type", index)
    if set(value) - required - optional:
        raise PublicationRefusal("request", "unknown_field", index)
    if required - set(value):
        raise PublicationRefusal("request", "missing_field", index)
    return value


def _path(value: object, field: str, index: int | None, *, root: bool) -> WorkspacePath:
    """The single-file path rules, then the publication's stricter spelling rules."""
    try:
        path = parse_path(value, field, allow_root=root)
    except (FilesRefusal, FilesArgumentError):
        raise PublicationRefusal(field, "invalid_path", index) from None
    text = path.text
    if text != value:  # the tolerated trailing `/` is an alias here
        raise PublicationRefusal(field, "noncanonical_name", index)
    if unicodedata.normalize("NFC", text) != text:
        raise PublicationRefusal(field, "noncanonical_name", index)
    if any(unicodedata.category(character) == "Cn" for character in text):
        # An unassigned code point may gain a decomposition in a later Unicode
        # version, and today's accepted name would then stop being canonical.
        raise PublicationRefusal(field, "noncanonical_name", index)
    return path


def _entry(value: object, index: int, root: WorkspacePath) -> tuple[dict[str, object], str]:
    entry = _fields(value, _ENTRY_FIELDS, _ENTRY_OPTIONAL, index)
    item_id = entry["item_id"]
    if type(item_id) is not str or _ITEM_ID.match(item_id) is None:
        raise PublicationRefusal("item_id", "invalid_value", index)
    path = _path(entry["relative_path"], "relative_path", index, root=False)
    full = WorkspacePath((*root.components, *path.components)).text
    if len(full.encode("utf-8")) > MAX_PATH_BYTES:
        raise PublicationRefusal("relative_path", "invalid_path", index)
    length = entry["byte_length"]
    if type(length) is not int or length < 0:
        raise PublicationRefusal("byte_length", "invalid_value", index)
    if length > MAX_UPLOAD_BYTES:
        raise PublicationRefusal("byte_length", "too_large", index)
    sha256 = entry["sha256"]
    if type(sha256) is not str or _SHA256.match(sha256) is None:
        raise PublicationRefusal("sha256", "invalid_value", index)
    intent = entry["intent"]
    if intent not in ("create", "replace"):
        raise PublicationRefusal("intent", "invalid_value", index)
    canonical: dict[str, object] = {
        "item_id": item_id,
        "relative_path": path.text,
        "byte_length": length,
        "sha256": sha256,
        "intent": intent,
    }
    if intent == "replace":
        if "expected_version" not in entry:
            raise PublicationRefusal("expected_version", "missing_field", index)
        if parse_version_token(entry["expected_version"]) is None:
            raise PublicationRefusal("expected_version", "invalid_value", index)
        canonical["expected_version"] = entry["expected_version"]
    elif "expected_version" in entry:
        raise PublicationRefusal("expected_version", "unexpected_field", index)
    return canonical, path.text


def _first_repeat(values: Sequence[str]) -> int | None:
    seen: set[str] = set()
    for index, value in enumerate(values):
        if value in seen:
            return index
        seen.add(value)
    return None


def parse_inventory(request: object) -> Inventory:
    """Validate one `files.publication.begin` request; pure, so nothing is reserved.

    The first failure in this order answers: envelope, schema version, workspace,
    root, key shape, entry count, each entry in input order, duplicate id,
    duplicate path, file/directory collision, parents, total bytes, manifest size.
    """
    begin = _fields(request, _BEGIN_FIELDS, frozenset(), None)
    version = begin["schema_version"]
    if type(version) is not int or version != SCHEMA_VERSION:
        raise PublicationRefusal("schema_version", "unsupported_schema_version")
    workspace_id = begin["workspace_id"]
    if type(workspace_id) is not str or _WORKSPACE_ID.match(workspace_id) is None:
        raise PublicationRefusal("workspace_id", "invalid_value")
    root = _path(begin["destination_root"], "destination_root", None, root=True)
    request_key = begin["request_key"]
    if type(request_key) is not str or _REQUEST_KEY.match(request_key) is None:
        raise PublicationRefusal("request_key", "invalid_value")
    entries = begin["entries"]
    if not isinstance(entries, list):
        raise PublicationRefusal("entries", "type")
    if not entries:
        raise PublicationRefusal("entries", "empty_manifest")
    if len(entries) > MAX_FILES:
        raise PublicationRefusal("entries", "too_large")
    parsed = [_entry(entry, index, root) for index, entry in enumerate(entries)]
    items = [entry for entry, _ in parsed]
    paths = [path for _, path in parsed]
    repeated = _first_repeat([str(item["item_id"]) for item in items])
    if repeated is not None:
        raise PublicationRefusal("item_id", "duplicate_item_id", repeated)
    repeated = _first_repeat(paths)
    if repeated is not None:
        raise PublicationRefusal("relative_path", "duplicate_path", repeated)
    parents = {
        "/".join(parts[:depth])
        for parts in (path.split("/") for path in paths)
        for depth in range(1, len(parts))
    }
    for index, path in enumerate(paths):
        if path in parents:
            raise PublicationRefusal("relative_path", "path_collision", index)
    if len(parents) > MAX_PARENTS:
        raise PublicationRefusal("entries", "too_many_parents")
    total = sum(int(str(item["byte_length"])) for item in items)
    if total > MAX_TOTAL_BYTES:
        raise PublicationRefusal("entries", "total_too_large")
    canonical = canonical_bytes(
        {
            "schema_version": SCHEMA_VERSION,
            "workspace_id": workspace_id,
            "destination_root": root.text,
            "entries": sorted(items, key=lambda item: str(item["item_id"])),
        }
    )
    if len(canonical) > MAX_MANIFEST_BYTES:
        raise PublicationRefusal("entries", "manifest_too_large")
    return Inventory(
        request_key=request_key,
        canonical=canonical,
        manifest_sha256=hashlib.sha256(canonical).hexdigest(),
        files=len(items),
        total_bytes=total,
        parents=tuple(sorted(parents, key=lambda parent: (parent.count("/"), parent))),
    )


# --- the request key window (R02 clause 2) -------------------------------------------


class KeyDecision(StrEnum):
    ADMIT = "admit"
    REPLAY = "replay"
    INTENT_CONFLICT = "intent_conflict"
    KEY_IN_FUTURE = "request_key_in_future"
    EXPIRED_INTENT = "expired_intent"


def decide_request_key(
    request_key: str,
    manifest_sha256: str,
    *,
    now: int,
    retained_manifest_sha256: str | None,
    settled_at: int | None = None,
) -> KeyDecision:
    """What a well-formed key means, after authorization, for its own creator scope.

    `retained_manifest_sha256` is the digest the store still holds for this key
    in this scope. A settled record past its retention counts as purged even
    before a sweep removes it, so the answer never depends on when GC ran.
    """
    match = _REQUEST_KEY.match(request_key)
    if match is None:
        raise PublicationRefusal("request_key", "invalid_value")
    retained = retained_manifest_sha256 is not None and (
        settled_at is None or now - settled_at <= RECEIPT_RETENTION_SECONDS
    )
    if retained:
        same = retained_manifest_sha256 == manifest_sha256
        return KeyDecision.REPLAY if same else KeyDecision.INTENT_CONFLICT
    if retained_manifest_sha256 is not None:
        return KeyDecision.EXPIRED_INTENT
    age = now - int(match.group(1))
    if age < -KEY_FUTURE_TOLERANCE_SECONDS:
        return KeyDecision.KEY_IN_FUTURE
    if age > KEY_FIRST_ADMISSION_SECONDS:
        return KeyDecision.EXPIRED_INTENT
    return KeyDecision.ADMIT


# --- settlement precedence (R02 clause 4, R03 F05, R04) --------------------------------

_PENDING_ITEMS: Final = frozenset(
    {
        "declared",
        "receiving",
        "staged",
        "waiting_parent",
        "pending_approval",
        "applying",
        "retryable_error",
    }
)
_UNSATISFIED_ITEMS: Final = frozenset({"conflict", "denied", "cancelled", "expired", "refused"})
_PENDING_PARENTS: Final = frozenset({"waiting_parent", "pending"})
_SETTLED_PARENTS: Final = frozenset(
    {"reused", "created", "denied", "externally_changed", "indeterminate", "cancelled"}
)
#: Every state a file or a folder of a publication can be in.
ROW_STATES: Final = (
    _PENDING_ITEMS
    | _UNSATISFIED_ITEMS
    | {"applied_unverified", "verified", "indeterminate"}
    | _PENDING_PARENTS
    | _SETTLED_PARENTS
)
_UNVERIFIED: Final = "INSTALLED_VERSION_UNVERIFIED"
#: What `refused` may never say: it means nothing visible was done.
_NOT_A_REFUSAL: Final = frozenset({None, _UNVERIFIED, "UNVERIFIED", "INDETERMINATE"})


@dataclass(frozen=True, slots=True)
class Aggregate:
    state: str
    terminal: bool
    item_counts: Mapping[str, int]
    parent_counts: Mapping[str, int]


def settle(
    items: Iterable[tuple[str, str | None]],
    parents: Iterable[str],
    *,
    fence: str | None = None,
) -> Aggregate:
    """The publication state of `(item state, reason)` pairs and parent outcomes.

    `fence` is the publication's own `cancelled` or `expired`, never an item's.
    """
    if fence not in (None, "cancelled", "expired"):
        raise ValueError("unknown fence")
    pairs, folders = list(items), list(parents)
    pending = installed = unknown = verified = 0
    approval = False
    for state, reason in pairs:
        if state == "applied_unverified":
            # Awaiting its observation, unless the observation was settled as lost.
            installed += 1
            if reason == _UNVERIFIED:
                unknown += 1
            else:
                pending += 1
        elif state == "verified":
            verified += 1
            installed += 1
        elif state == "indeterminate":
            unknown += 1
        elif state in _PENDING_ITEMS:
            pending += 1
            approval = approval or state == "pending_approval"
        elif state not in _UNSATISFIED_ITEMS:
            raise ValueError("unknown item state")
        elif state == "refused" and reason in _NOT_A_REFUSAL:
            raise ValueError("a refusal states its definitive reason")
        elif state == "conflict" and reason == ExternalChangeDisplaced.CODE:
            installed += 1  # the name changed; both kept versions are history
    for outcome in folders:
        if outcome in _PENDING_PARENTS:
            pending += 1
            approval = approval or outcome == "pending"
        elif outcome not in _SETTLED_PARENTS:
            raise ValueError("unknown parent outcome")
    unknown += folders.count("indeterminate")
    mutated = installed + folders.count("created")
    if pending:
        state = "AWAITING_APPROVAL" if approval else "APPLYING"
    elif unknown:
        state = "PARTIAL"
    elif verified == len(pairs):
        state = "VERIFIED"
    elif mutated:
        state = "PARTIAL"
    elif fence is not None:
        state = fence.upper()
    else:
        state = "FAILED"
    return Aggregate(
        state=state,
        terminal=not pending,
        item_counts=dict(Counter(state for state, _ in pairs)),
        parent_counts=dict(Counter(folders)),
    )

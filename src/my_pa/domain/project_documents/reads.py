"""WP-PDI-3: the pure rules of the eight `project_documents.*` reads (PDI-PLAT-12-14, 17).

Standard library only. Nothing here touches a database, a clock or a request.

**Limits** (PLAT-13, enforced by the server, never by client goodwill):
metadata search 25 by default and 50 at most; content hits 10 and 30; `family`,
`related` and `changes` 25 and 50; an excerpt at most `MAX_EXCERPT_CHARS`
(1,200, the default), configurable per request down to `MIN_EXCERPT_CHARS`;
`read` returns at most `MAX_READ_LOCATORS` named passages and
`MAX_HISTORY_ROWS` history rows.

**Query** (`parse_query`, PLAT-13). The query is untrusted text: it is never
interpreted as an operator language and never spliced into SQL. It is split
into whitespace groups; each group is split on the same punctuation the catalog
splits names and paths on (`. / _ -` and any other non-word character), so a
group of one token is a word and a group of several (`E-101`, `RFI-012`,
`Spec.pdf`) is an adjacency phrase. Groups whose single token is a document
*role* word (`ROLE_WORDS`: bid, leveling, comparison, scope, proposal, ...)
are role alternatives: when the query also names a subject group, every subject
group is required (AND) and the role groups only rank (so "electrical bid
leveling scope comparison" requires "electrical" and prefers files that also
say leveling or bid); a query of role words only requires every one (AND). A
plural single token also matches its singular (`drawings` | `drawing`), and the
few spelling alternates in `ALTERNATES` match each other. `match = "all"`
requires every group. There is no OR, phrase or negation syntax: quotes, `|`,
`!`, `&`, `:` and `*` are punctuation.

**Cursor** (PLAT-13/17). The repository's versioned binding cursor (the
project-reports envelope): the unpadded base64url of canonical JSON
`{"v": 1, "b": <binding>, "s": <scope>, "p": <position>, "k": <check>}`, at most
`MAX_CURSOR_CHARACTERS`. It carries no authority; the server re-derives
everything on every page.

* `b` binds the token to one request: the capability, the Principal, the
  project, the normalized request without its cursor and limit, and the cursor
  version. Another Principal's or project's token, or any changed query,
  filter or mode, is `conflict` / `cursor`.
* `s` binds it to what the read saw: the active INDEX, ENRICHMENT and CONTENT
  admissions, the ranking version and the caller's grant digest on the eight
  reads. A head that moved between pages answers `stale_cursor` with no rows,
  so pages from two generations never mix.
* `p` is the last emitted row's key in the read's total order.
* `k` is an **integrity check, not a tamper-proof signature**: an unkeyed
  SHA-256 over `v`, `b`, `s` and `p`, so an accidentally edited or truncated
  token is `invalid_request` / `cursor` before any binding is compared. Anyone
  can compute it, so it is never trusted for authority: `b` and `s` are
  re-derived from the session Principal, the request and the grants on every
  page and compared, and the project is resolved again, so a forged token can
  only name a position inside the caller's own scope. (The repository's keyed
  cursor secrets are per feature, e.g. the GoodNotes pull key; none is general.)

**Citations** (`safe_web_url`, PLAT-14). Only an `https` URL with no userinfo
is served. Its fragment is dropped, and so is every query parameter except
the standard SharePoint `Doc.aspx` viewer parameters (`sourcedoc`, `file`,
`action`, `mobileredirect`) on a `Doc.aspx` path; a temporary transfer URL's
token, `tempauth` or any other parameter never survives.

**Modified-time bounds** (`parse_bound`, `parse_observed_instant`). Compared as
UTC instants, never as strings. A bound without a zone is UTC; a date-only
`modified_from` is that day's 00:00 UTC and a date-only `modified_to` is
inclusive of that whole UTC day. A stored value that is not an ISO-8601 instant
never matches a bounded filter.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Final
from urllib.parse import unquote, urlsplit, urlunsplit

from my_pa.domain.project_documents.lexicon import Expansion, expand

__all__ = [
    "ALTERNATES",
    "CURSOR_VERSION",
    "DEFAULT_CONTENT_LIMIT",
    "DEFAULT_PAGE_LIMIT",
    "DEFAULT_SEARCH_LIMIT",
    "MAX_CONTENT_LIMIT",
    "MAX_CURSOR_CHARACTERS",
    "MAX_EXCERPT_CHARS",
    "MAX_HISTORY_ROWS",
    "MAX_PAGE_LIMIT",
    "MAX_QUERY_CHARACTERS",
    "MAX_READ_LOCATORS",
    "MAX_SEARCH_LIMIT",
    "MIN_EXCERPT_CHARS",
    "OBSERVED_INSTANT_NAIVE",
    "OBSERVED_INSTANT_ZONED",
    "PROJECT_DOCUMENT_READS",
    "RANKING_VERSION",
    "ROLE_WORDS",
    "CursorMalformedError",
    "Eligibility",
    "EvidenceKind",
    "Excerpt",
    "Explanation",
    "HistoryRow",
    "ItemFilters",
    "ItemHit",
    "ItemRecord",
    "LibraryCoverage",
    "MatchMode",
    "ObservedItem",
    "ParsedQuery",
    "PassageHit",
    "QueryGroup",
    "QueryRefusedError",
    "ReadCursor",
    "SearchMode",
    "VariantRow",
    "cursor_binding",
    "cursor_scope",
    "decode_cursor",
    "encode_cursor",
    "excerpt",
    "excerpt_at",
    "grant_digest",
    "parse_bound",
    "parse_observed_instant",
    "parse_query",
    "safe_web_url",
]

# --- limits ---------------------------------------------------------------------

DEFAULT_SEARCH_LIMIT: Final = 25
MAX_SEARCH_LIMIT: Final = 50
DEFAULT_CONTENT_LIMIT: Final = 10
MAX_CONTENT_LIMIT: Final = 30
#: `family`, `related` and `changes`.
DEFAULT_PAGE_LIMIT: Final = 25
MAX_PAGE_LIMIT: Final = 50
MAX_EXCERPT_CHARS: Final = 1200
MIN_EXCERPT_CHARS: Final = 80
MAX_READ_LOCATORS: Final = 20
MAX_HISTORY_ROWS: Final = 20
MAX_QUERY_CHARACTERS: Final = 200
#: At most this many query groups are used (the rest is refused, not dropped).
MAX_QUERY_GROUPS: Final = 12
#: Raised whenever the ranking of `search` or `content_search` changes, so a
#: cursor of the old ranking answers `stale_cursor`.
RANKING_VERSION: Final = 4

#: The eight reads; a cursor's scope digest covers the caller's grants on them.
PROJECT_DOCUMENT_READS: Final = frozenset(
    {
        "project_documents.changes",
        "project_documents.content_search",
        "project_documents.coverage",
        "project_documents.family",
        "project_documents.read",
        "project_documents.related",
        "project_documents.search",
        "project_documents.status",
    }
)


class EvidenceKind(StrEnum):
    """PLAT-14 `evidence_kind`. `live_source_verified` is never produced here."""

    INDEXED_METADATA = "indexed_metadata"
    METADATA_CLASSIFICATION = "metadata_classification"
    MODEL_SUMMARY = "model_summary"
    SOURCE_PASSAGE_AS_CAPTURED = "source_passage_as_captured"
    HISTORICAL = "historical"


class Eligibility(StrEnum):
    """PLAT-14 `current_eligibility` of one returned row."""

    #: The active INDEX's exact source version of a current live file.
    CURRENT_EXACT_VERSION = "current_exact_version"
    #: An admitted version the active INDEX no longer serves (explicit request only).
    HISTORICAL = "historical"


class Explanation(StrEnum):
    """Why a read answered what it did (PLAT-13: no match is not absence)."""

    MATCHED = "matched"
    NO_MATCH = "no_match"
    #: The kind's producer pointer was never observed.
    PUBLICATION_ABSENT = "publication_absent"
    #: A pointer was observed but no generation of the kind is admitted.
    NOT_ADMITTED = "not_admitted"
    #: Nothing matched while the kind's admission is behind its pointer or failed.
    STALE = "stale"
    #: Nothing matched while the kind covers only part of the current files.
    PARTIAL_COVERAGE = "partial_coverage"
    #: The kind is not enabled for serving, or the item is withheld.
    PERMISSION_UNAVAILABLE = "permission_unavailable"
    #: Semantic retrieval is not built (PDI-4); no semantic result is invented.
    SEMANTIC_UNAVAILABLE = "semantic_unavailable"
    #: A cursor of an earlier generation: restart without it.
    STALE_CURSOR = "stale_cursor"


class SearchMode(StrEnum):
    LEXICAL = "lexical"
    SEMANTIC = "semantic"
    HYBRID = "hybrid"


class MatchMode(StrEnum):
    #: Subject groups AND; role groups rank only (module docstring).
    AUTO = "auto"
    #: Every group required.
    ALL = "all"


# --- query ----------------------------------------------------------------------

#: Document role and intent words: alternatives, never all mandatory beside a subject.
ROLE_WORDS: Final = frozenset(
    {
        "agreement",
        "analysis",
        "approval",
        "atp",
        "bid",
        "bids",
        "budget",
        "change",
        "comparison",
        "compare",
        "contract",
        "estimate",
        "leveling",
        "levelling",
        "letter",
        "log",
        "matrix",
        "memo",
        "minutes",
        "proposal",
        "proposals",
        "quote",
        "quotes",
        "recommendation",
        "report",
        "review",
        "scope",
        "sheet",
        "submittal",
        "submittals",
        "summary",
        "tab",
        "tabulation",
        "transmittal",
    }
)
#: Spelling alternates that match each other (single tokens only).
ALTERNATES: Final[Mapping[str, tuple[str, ...]]] = {
    "leveling": ("levelling",),
    "levelling": ("leveling",),
}
_SPLIT: Final = re.compile(r"[\W_]+", re.UNICODE)
_CONTROL: Final = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


@dataclass(frozen=True, slots=True)
class QueryGroup:
    """One whitespace group: its tokens (a phrase when several) and alternates."""

    tokens: tuple[str, ...]
    role: bool
    #: Single-token alternates (plural stem, spelling, lexicon) matched as OR.
    alternates: tuple[str, ...] = ()
    #: WP-PDI-16: multi-token alternates (lexicon phrases), each an adjacency
    #: phrase, matched as OR inside this group only.
    phrases: tuple[tuple[str, ...], ...] = ()
    #: WP-PDI-16: the lexicon rule that expanded this group (`term`, `sheet`,
    #: `csi`, `revision`) and the document role it names, if any.
    rule: str | None = None
    names_role: str | None = None
    #: WP-PDI-16 cc1 (F11): a group merged from several whitespace groups keeps
    #: each merged *subject* group's own forms as a part; the group matches when
    #: every part matches (the unexpanded query's AND) or any lexicon form does,
    #: so merging only ever adds matches. Empty for an unmerged group.
    parts: tuple[tuple[tuple[str, ...], ...], ...] = ()

    @property
    def phrase(self) -> str:
        return " ".join(self.tokens)

    @property
    def forms(self) -> tuple[tuple[str, ...], ...]:
        """Every form this group matches: its tokens, then each alternate."""
        return (self.tokens, *((token,) for token in self.alternates), *self.phrases)


@dataclass(frozen=True, slots=True)
class ParsedQuery:
    """The normalized query: what is required, what only ranks, and the raw identity."""

    text: str
    required: tuple[QueryGroup, ...]
    ranking_only: tuple[QueryGroup, ...]
    #: The trimmed query exactly as typed, for exact id / eTag / name matches.
    exact: str

    @property
    def groups(self) -> tuple[QueryGroup, ...]:
        return self.required + self.ranking_only

    @property
    def terms(self) -> tuple[str, ...]:
        """Every distinct token, for excerpt anchoring."""
        seen: dict[str, None] = {}
        for group in self.groups:
            for form in group.forms:
                for token in form:
                    seen.setdefault(token, None)
        return tuple(seen)


class QueryRefusedError(ValueError):
    """The query is empty, too long, holds a control character or too many groups."""


#: An English possessive (`electrician's`, straight or curly apostrophe): the
#: word itself, not a phrase of the word and a stray `s` (cc1 addendum).
_POSSESSIVE: Final = re.compile(r"(?<=[a-z0-9])['\u2019]s\b")


def _chunk_tokens(chunk: str) -> tuple[str, ...]:
    text = _POSSESSIVE.sub("", chunk.lower())
    return tuple(token for token in _SPLIT.split(text) if token)


def _group(
    expansion: Expansion, role: bool, parts: tuple[tuple[tuple[str, ...], ...], ...] = ()
) -> QueryGroup:
    """One query group from its lexicon expansion (`domain.project_documents.lexicon`)."""
    tokens = expansion.tokens
    singles: list[str] = []
    phrases: list[tuple[str, ...]] = []
    for form in expansion.forms[1:]:
        if len(form) == 1:
            singles.append(form[0])
        else:
            phrases.append(form)
    if len(tokens) == 1:
        for alternate in ALTERNATES.get(tokens[0], ()):
            if alternate not in singles:
                singles.append(alternate)
    return QueryGroup(
        tokens=tokens,
        role=role,
        alternates=tuple(singles),
        phrases=tuple(phrases),
        rule=expansion.rule,
        names_role=expansion.role,
        parts=parts,
    )


def parse_query(raw: str, match: MatchMode = MatchMode.AUTO) -> ParsedQuery:
    """The query's groups (module docstring); `QueryRefusedError` when unusable.

    WP-PDI-16: the whitespace groups pass through the construction lexicon
    (`lexicon.expand`): adjacent groups that spell one term, sheet number, CSI
    section or revision token become one group, and each group gains its
    lexicon forms as OR alternatives inside it (never across groups). A merged
    group is a role group only when every group it merged was one, so the AND
    of the subject groups is never loosened. Merging is a pure expansion (cc1
    F11): a merged group keeps its subject groups as `parts` and matches their
    AND as well as its lexicon forms, so a query never loses a match it had
    unexpanded (`change order` still matches `order` anywhere, as before, and
    also `change order` the phrase). The group bound applies to the query's own
    groups before merging.
    """
    text = raw.strip()
    if not text or len(text) > MAX_QUERY_CHARACTERS or _CONTROL.search(text):
        raise QueryRefusedError("query")
    chunks = [tokens for chunk in text.split() if (tokens := _chunk_tokens(chunk))]
    groups: list[QueryGroup] = []
    seen: set[tuple[str, ...]] = set()
    at = 0
    for expansion in expand(chunks):
        width = 0
        merged: list[tuple[str, ...]] = []
        while sum(len(chunk) for chunk in merged) < len(expansion.tokens):
            merged.append(chunks[at + width])
            width += 1
        at += width
        is_roles = [len(chunk) == 1 and chunk[0] in ROLE_WORDS for chunk in merged]
        role = all(is_roles)
        if expansion.tokens in seen:
            continue
        seen.add(expansion.tokens)
        parts: tuple[tuple[tuple[str, ...], ...], ...] = ()
        if len(merged) > 1:
            # Each merged group's own forms, its role words left out unless the
            # whole group is a role group (they only ranked before merging).
            parts = tuple(
                _group(single, False).forms
                for chunk, is_role in zip(merged, is_roles, strict=True)
                if role or not is_role
                for single in expand([chunk])
            )
        groups.append(_group(expansion, role, parts))
    # The bound counts the query's own groups, before merging (cc1 F11).
    if not groups or len(groups) > MAX_QUERY_GROUPS or len(set(chunks)) > MAX_QUERY_GROUPS:
        raise QueryRefusedError("query")
    subjects = tuple(group for group in groups if not group.role)
    roles = tuple(group for group in groups if group.role)
    if match is MatchMode.ALL or not subjects:
        return ParsedQuery(text=text, required=tuple(groups), ranking_only=(), exact=text)
    return ParsedQuery(text=text, required=subjects, ranking_only=roles, exact=text)


# --- excerpts -------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Excerpt:
    """An exact substring of a captured passage and where it sits in it."""

    text: str
    start: int
    end: int
    truncated: bool


def excerpt(text: str, terms: Iterable[str], limit: int) -> Excerpt:
    """At most `limit` characters of `text`, around the first matched term if any.

    Always an exact substring (a quote, never a paraphrase); offsets are in
    characters of the stored passage.
    """
    if len(text) <= limit:
        return Excerpt(text=text, start=0, end=len(text), truncated=False)
    # Matched case-insensitively on the original text: lower-casing can change a
    # string's length ("İ" becomes two characters) and would shift the anchor.
    first = min(
        (
            found.start()
            for term in terms
            if term and (found := re.search(re.escape(term), text, re.IGNORECASE))
        ),
        default=0,
    )
    start = max(0, min(first - limit // 4, len(text) - limit))
    end = start + limit
    return Excerpt(text=text[start:end], start=start, end=end, truncated=True)


def excerpt_at(text: str, start: int, limit: int) -> Excerpt:
    """At most `limit` characters of `text` beginning near offset `start` (WP-PDI-4).

    For a passage found by its meaning: the excerpt shows the matched chunk's
    start, never a paraphrase. Always an exact substring of the stored passage.
    """
    if len(text) <= limit:
        return Excerpt(text=text, start=0, end=len(text), truncated=False)
    begin = max(0, min(start, len(text) - limit))
    return Excerpt(text=text[begin : begin + limit], start=begin, end=begin + limit, truncated=True)


# --- citations ------------------------------------------------------------------


#: The standard SharePoint `Doc.aspx` viewer parameters a citation may keep.
_DOC_ASPX_PARAMETERS: Final = frozenset({"sourcedoc", "file", "action", "mobileredirect"})


def safe_web_url(value: str | None) -> str | None:
    """The canonical safe form of `value`, or `None` when it cannot be made safe.

    `https` only, no userinfo. The fragment is dropped; on a `Doc.aspx` path the
    standard viewer parameters are kept in their order, and every other query
    parameter (tokens, `tempauth`, cache busters) is dropped.
    """
    if not value or len(value) > 2048 or _CONTROL.search(value) or any(c.isspace() for c in value):
        return None
    try:
        parts = urlsplit(value)
        hostname = parts.hostname
        username, password = parts.username, parts.password
    except ValueError:
        return None
    if parts.scheme != "https" or not hostname or username is not None or password is not None:
        return None
    kept = ""
    if parts.path.lower().endswith("/doc.aspx"):
        # Each kept parameter is copied exactly as captured (never re-encoded).
        kept = "&".join(
            segment
            for segment in parts.query.split("&")
            if unquote(segment.partition("=")[0]).lower() in _DOC_ASPX_PARAMETERS
        )
    return urlunsplit((parts.scheme, parts.netloc, parts.path, kept, ""))


# --- modified-time bounds ----------------------------------------------------------

_DATE_ONLY: Final = re.compile(r"\A[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
#: The stored `last_modified_utc` forms a bounded filter compares: an ISO-8601
#: date-time with a zone (`Z` or `+hh:mm`), or without one (read as UTC). Written
#: so PostgreSQL (`~`) and Python (`re`) read them identically; anything else
#: never matches a bounded filter.
_INSTANT_STEM: Final = "^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(:[0-9]{2}([.][0-9]{1,6})?)?"
OBSERVED_INSTANT_ZONED: Final = _INSTANT_STEM + "(Z|[+-][0-9]{2}:[0-9]{2})$"
OBSERVED_INSTANT_NAIVE: Final = _INSTANT_STEM + "$"


def _instant(value: str) -> datetime | None:
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        found = datetime.fromisoformat(text)
    except ValueError:
        return None
    return found.replace(tzinfo=UTC) if found.tzinfo is None else found.astimezone(UTC)


def parse_bound(value: str, *, end: bool) -> datetime:
    """A request's `modified_from` (`end=False`) or `modified_to` (`end=True`) as UTC.

    A date-only `modified_to` covers that whole UTC day (its last microsecond).
    `ValueError` if `value` is not an instant (the request validator's form).
    """
    found = _instant(value)
    if found is None:
        raise ValueError("not an ISO-8601 instant")
    if end and _DATE_ONLY.fullmatch(value.strip()):
        return found + timedelta(days=1) - timedelta(microseconds=1)
    return found


def parse_observed_instant(value: str | None) -> datetime | None:
    """A stored `last_modified_utc` as UTC, or `None` when it is not an instant."""
    if not value or len(value) > 64 or "\n" in value:
        return None
    if (
        re.match(OBSERVED_INSTANT_ZONED, value) is None
        and re.match(OBSERVED_INSTANT_NAIVE, value) is None
    ):
        return None
    return _instant(value)


# --- cursor ---------------------------------------------------------------------

CURSOR_VERSION: Final = 1
MAX_CURSOR_CHARACTERS: Final = 2048
_KEYS: Final = frozenset({"v", "b", "s", "p", "k"})
_BASE64URL: Final = re.compile(r"\A[A-Za-z0-9_-]{1,2048}\Z")
_HEX_DIGEST: Final = re.compile(r"\A[0-9a-f]{64}\Z")
_MAX_POSITION_ITEMS: Final = 6
_MAX_POSITION_TEXT: Final = 512
_MAX_INTEGER: Final = 2**62


class CursorMalformedError(ValueError):
    """The token's encoding, length, version, keys, check or position shape is wrong."""


@dataclass(frozen=True, slots=True)
class ReadCursor:
    binding: str
    scope: str
    #: The last emitted row's key: strings and non-negative integers only.
    position: tuple[str | int, ...]


def _canonical(document: object) -> bytes:
    return json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "ascii"
    )


def _sha256(document: object) -> str:
    return hashlib.sha256(_canonical(document)).hexdigest()


def grant_digest(grants: Iterable[tuple[str, str | None]] | None) -> str | None:
    """SHA-256 over the caller's sorted grants on the eight reads; `None` for a local caller."""
    if grants is None:
        return None
    relevant = sorted(
        {(name, purpose or "") for name, purpose in grants if name in PROJECT_DOCUMENT_READS}
    )
    return _sha256([list(pair) for pair in relevant])


def cursor_binding(
    *, capability: str, principal_id: str, project_id: str, request: Mapping[str, object]
) -> str:
    """`b`: one normalized request (without cursor and limit) of one Principal and project."""
    return _sha256(
        {
            "capability": capability,
            "cursor_version": CURSOR_VERSION,
            "principal_id": principal_id,
            "project_id": project_id,
            "request": dict(request),
        }
    )


def cursor_scope(*, generations: Mapping[str, str | None], grants: str | None) -> str:
    """`s`: the active admissions the read used, the ranking version and the grant digest."""
    return _sha256(
        {
            "generations": dict(sorted(generations.items())),
            "grants": grants,
            "ranking_version": RANKING_VERSION,
        }
    )


def _check(binding: str, scope: str, position: list[str | int]) -> str:
    return _sha256({"b": binding, "p": position, "s": scope, "v": CURSOR_VERSION})


def encode_cursor(cursor: ReadCursor) -> str:
    """The opaque token; `ValueError` if it would exceed `MAX_CURSOR_CHARACTERS`."""
    position = list(cursor.position)
    payload = _canonical(
        {
            "b": cursor.binding,
            "k": _check(cursor.binding, cursor.scope, position),
            "p": position,
            "s": cursor.scope,
            "v": CURSOR_VERSION,
        }
    )
    token = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    if len(token) > MAX_CURSOR_CHARACTERS:
        raise ValueError("a project-documents cursor exceeds 2048 characters")
    return token


def _position_item(value: object) -> str | int:
    if type(value) is int and 0 <= value <= _MAX_INTEGER:
        return value
    if isinstance(value, str) and len(value) <= _MAX_POSITION_TEXT:
        return value
    raise CursorMalformedError("a cursor position item is malformed")


def decode_cursor(
    token: object, position: Callable[[tuple[str | int, ...]], bool] | None = None
) -> ReadCursor:
    """Shape and check only; nothing is compared with a request, Principal or scope.

    `position` (optional) validates the read's own position shape.
    """
    if (
        not isinstance(token, str)
        or len(token) > MAX_CURSOR_CHARACTERS
        or _BASE64URL.fullmatch(token) is None
    ):
        raise CursorMalformedError("the cursor is not base64url")
    padded = token + "=" * (-len(token) % 4)
    try:
        raw = base64.b64decode(padded.encode("ascii"), altchars=b"-_", validate=True)
        decoded = json.loads(raw.decode("ascii"))
    except (binascii.Error, UnicodeDecodeError, ValueError) as error:
        raise CursorMalformedError("the cursor does not decode") from error
    if not isinstance(decoded, dict) or set(decoded) != _KEYS:
        raise CursorMalformedError("the cursor has the wrong keys")
    version = decoded["v"]
    if type(version) is not int or version != CURSOR_VERSION:
        raise CursorMalformedError("the cursor version is unknown")
    for key in ("b", "s", "k"):
        value = decoded[key]
        if not isinstance(value, str) or _HEX_DIGEST.fullmatch(value) is None:
            raise CursorMalformedError("a cursor digest is malformed")
    items = decoded["p"]
    if not isinstance(items, list) or not 1 <= len(items) <= _MAX_POSITION_ITEMS:
        raise CursorMalformedError("the cursor position is malformed")
    parsed = tuple(_position_item(item) for item in items)
    if decoded["k"] != _check(decoded["b"], decoded["s"], list(parsed)):
        raise CursorMalformedError("the cursor check does not match")
    if position is not None and not position(parsed):
        raise CursorMalformedError("the cursor position has the wrong shape")
    return ReadCursor(binding=decoded["b"], scope=decoded["s"], position=parsed)


# --- read records (the port's answers) ------------------------------------------


@dataclass(frozen=True, slots=True)
class ItemFilters:
    """`search`'s structured filters; every supplied one constrains (PLAT-13)."""

    drive_id: str | None = None
    library: str | None = None
    doc_type: str | None = None
    vendor: str | None = None
    csi_division: str | None = None
    #: A file extension without the dot, lower case.
    extension: str | None = None
    #: `any`, `enriched` (a current eligible enrichment join) or `unenriched`.
    enrichment: str = "any"
    #: Inclusive bounds on the observed source modification time (ISO-8601 UTC).
    modified_from: str | None = None
    modified_to: str | None = None


@dataclass(frozen=True, slots=True)
class ItemHit:
    """One current file of the metadata projection, ranked."""

    score: int
    exact: bool
    drive_id: str
    item_id: str
    library_side: str
    item_name: str
    tree_path: str
    web_url: str
    source_etag: str
    size_bytes: str
    last_modified_utc: str
    index_publication_id: str
    enrichment_publication_id: str | None
    enrichment_join: str | None
    doc_type: str | None
    csi_division: str | None
    vendor: str | None
    keywords: str | None
    summary: str | None
    confidence: str | None
    classification_method: str | None
    enrichment_status: str | None
    enriched_utc: str | None
    enrichment_version: str | None
    #: The selected current content variant's coverage, `None` without content.
    content_coverage: str | None


@dataclass(frozen=True, slots=True)
class PassageHit:
    """One captured passage matching a content query, with its object provenance."""

    score: int
    drive_id: str
    item_id: str
    library_side: str
    item_name: str | None
    web_url: str | None
    source_etag: str
    source_sha256: str
    version_key: str
    extraction_profile: str
    extractor_version: str
    object_coverage: str
    inspected_units: int | None
    total_units: int | None
    source_verified_utc: str
    ordinal: int
    locator: str
    text: str
    extraction_method: str
    passage_coverage: str
    selected_variant: bool
    content_publication_id: str
    index_publication_id: str | None
    historical: bool
    #: WP-PDI-16: the version's own tree path (current: the INDEX path; historical:
    #: its newest observation's) and the advisory enrichment `doc_type` (current
    #: only), for document roles, revisions and per-version association paths.
    tree_path: str | None = None
    doc_type: str | None = None


@dataclass(frozen=True, slots=True)
class ItemRecord:
    """One stable source item of the project and whether it may be served."""

    drive_id: str
    item_id: str
    library_side: str
    item_kind: str
    presence: str
    #: An operator or producer withholding (current and history excluded).
    withheld: bool


@dataclass(frozen=True, slots=True)
class HistoryRow:
    """One INDEX observation of an item, newest admission first."""

    admission_id: str
    publication_id: str
    admission_state: str
    source_observed_utc: str
    source_etag: str
    item_name: str
    tree_path: str
    web_url: str
    size_bytes: str
    last_modified_utc: str
    match_status: str
    etag_conflict: bool


@dataclass(frozen=True, slots=True)
class VariantRow:
    """One admitted content object of an item (current or historical)."""

    version_key: str
    source_etag: str
    source_sha256: str
    extraction_profile: str
    extractor_version: str
    coverage: str
    inspected_units: int | None
    total_units: int | None
    gaps: tuple[str, ...]
    passage_count: int
    content_publication_id: str
    source_verified_utc: str
    #: `True` for a current variant; `selected` is the one served by default.
    current: bool
    selected: bool


@dataclass(frozen=True, slots=True)
class ObservedItem:
    """One live-or-not INDEX row as the generation diff and change events need it."""

    side: str
    item_kind: str
    live: bool
    source_etag: str
    size_bytes: str
    tree_path: str
    item_name: str
    last_modified_utc: str
    #: The captured webUrl as observed (unvalidated; served only via `safe_web_url`).
    web_url: str = ""


@dataclass(frozen=True, slots=True)
class LibraryCoverage:
    """One library's current inventory, enrichment and content figures."""

    library_side: str
    drive_id: str
    current_files: int
    enriched_files: int
    enrichment_joins: Mapping[str, int]
    content_items: int
    content_coverage: Mapping[str, int]
    current_passages: int

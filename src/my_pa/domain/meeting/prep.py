"""PREPLOOP WP2: prep runs -- a manifest of items with evidence, and its rendering.

Pure domain: nothing here persists, mints an identifier or reads a clock.

**A run is a manifest, the markdown a rendering.** A prep client submits items
(`PrepItemKind`, a title, a rationale, whether it expects the item discussed,
and evidence refs); `render_prep_markdown` turns the manifest into the
Meeting's prep text, deterministically: the same manifest always renders the
same bytes (AC2.2), and the bytes name no identifier minted at submit time, so
a re-submission renders what the first did.

**Evidence.** A my-pa ref names a record by kind and opaque id
(`RECORD_EVIDENCE_ID_KINDS`); the application proves each exists in the
caller's own partition before anything is stored (AC2.1). A SharePoint ref is
stored exactly as reported (an `https` URL, the drive item id, title, last
modified instant and the plan query that found it) and never fetched (D-4).
WP-PDI-6: a `project_document` ref names one captured version of a registered
Project's document (project, drive, item, source eTag, and optionally the
passage locator); the application proves it is the caller's project's exact
current version before anything is stored, and renders it by its PDI citation.

**The brief (`prep_render_v2`, cited in `prep_render_v3`).** A client may also
send `brief_markdown`, the formatted, cited brief it wrote (1..300,000 code
points, nonblank). With one, the Meeting's prep is that brief verbatim plus one
deterministic footer line
(`render_prep_markdown`; WP-CITE's v3 names no id in it); the items stay on the run, the
machine-readable manifest of what the brief expects to come up, readable
through `prep.run.read`. Without one, the prep is the item list, as before.

**Idempotent by content.** `PrepRunRequest.content_sha256` is the SHA-256 of
the canonical manifest document (sorted keys, items in order, and the brief's
SHA-256 or null), so the same items and brief for the same Meeting are the
same run whoever sends it, and the same items with another brief a new run.

**Platforms.** `prep_platform` is derived from the authenticated OAuth client
(`parse_client_platforms`: the operator's `platform=client_id` list), never
from the payload: `local` for a local caller, `other` for an unlisted client.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Final
from urllib.parse import quote, urlsplit

from my_pa.domain.common.citation import (
    eastern_date,
    eastern_time,
    escape_field,
    file_name_citation,
    name_in_address,
    place_words,
    with_place,
)
from my_pa.domain.common.identifiers import IdKind, InvalidIdentifierError, validate_identifier
from my_pa.domain.common.time import ensure_utc, format_rfc3339

__all__ = [
    "MAX_BRIEF_CHARACTERS",
    "MAX_EVIDENCE_PER_ITEM",
    "MAX_ITEM_RATIONALE_CHARACTERS",
    "MAX_ITEM_TITLE_CHARACTERS",
    "MAX_PREP_ITEMS",
    "MAX_PROJECT_DOCUMENT_ID_CHARACTERS",
    "MAX_PROJECT_DOCUMENT_LOCATOR_CHARACTERS",
    "MAX_RUNS_READ",
    "MAX_SHAREPOINT_QUERY_ID_CHARACTERS",
    "MAX_SHAREPOINT_TITLE_CHARACTERS",
    "MAX_SHAREPOINT_URL_CHARACTERS",
    "PREP_ITEM_RULE",
    "PREP_RENDER_RULE",
    "RECORD_EVIDENCE_ID_KINDS",
    "EvidenceKind",
    "EvidenceRef",
    "PrepField",
    "PrepInvalidError",
    "PrepItemInput",
    "PrepItemKind",
    "PrepPlatform",
    "PrepRunRequest",
    "document_citation_key",
    "parse_client_platforms",
    "platform_of_client",
    "render_prep_markdown",
]

#: The rule the rendering follows; stored on every run. `prep_render_v2`: a
#: brief, when sent, verbatim with a footer line; otherwise the item list.
#: `prep_render_v3` (WP-CITE): the same, with every evidence record shown as its
#: citation and no my-pa id shown bare.
PREP_RENDER_RULE: Final = "prep_render_v3"
#: How the last line of a prep with a brief begins. It is about the run, not the Meeting.
RUN_FOOTER_START: Final = "_Prep run: "
#: The longest `brief_markdown`, in code points.
MAX_BRIEF_CHARACTERS: Final = 300_000
#: The item and evidence validation rule; stored on every run.
PREP_ITEM_RULE: Final = "prep_items_v1"

#: At most this many items per run.
MAX_PREP_ITEMS: Final = 40
#: An item title, in code points (one line).
MAX_ITEM_TITLE_CHARACTERS: Final = 300
#: An item rationale, in code points.
MAX_ITEM_RATIONALE_CHARACTERS: Final = 2000
#: At most this many evidence refs per item.
MAX_EVIDENCE_PER_ITEM: Final = 10
#: A SharePoint URL, its title, drive item id and plan query id, in code points.
MAX_SHAREPOINT_URL_CHARACTERS: Final = 2048
MAX_SHAREPOINT_TITLE_CHARACTERS: Final = 500
MAX_SHAREPOINT_DRIVE_ITEM_ID_CHARACTERS: Final = 256
MAX_SHAREPOINT_QUERY_ID_CHARACTERS: Final = 64
#: WP-PDI-6: a project document ref's drive, item and eTag, and its locator.
MAX_PROJECT_DOCUMENT_ID_CHARACTERS: Final = 512
MAX_PROJECT_DOCUMENT_LOCATOR_CHARACTERS: Final = 300
#: `prep.run.read` answers at most this many runs, newest first.
MAX_RUNS_READ: Final = 20

_CONTROL: Final = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_LINE_BREAK: Final = re.compile(r"[\r\n]")
_WHITESPACE: Final = re.compile(r"\s+")
_QUERY_ID: Final = re.compile(r"\A[A-Za-z0-9_.:-]{1,64}\Z")
_PLATFORM_ENTRY: Final = re.compile(r"\A([a-z]+)=([A-Za-z0-9_.:-]{1,256})\Z")


class PrepItemKind(StrEnum):
    """The eight kinds of prep item (PLAN WP2)."""

    TOPIC = "topic"
    OPEN_ITEM = "open_item"
    DECISION_PENDING = "decision_pending"
    RISK = "risk"
    RFI = "rfi"
    SUBMITTAL = "submittal"
    CONSTRAINT = "constraint"
    FOLLOW_UP = "follow_up"


class EvidenceKind(StrEnum):
    """What an evidence ref names: one of the six my-pa record kinds, or SharePoint."""

    COMMUNICATION_MESSAGE = "communication_message"
    MEETING = "meeting"
    CAPTURE = "capture"
    CONSTRAINT = "constraint"
    KNOWLEDGE_ASSERTION = "knowledge_assertion"
    PROJECT_REPORT = "project_report"
    SHAREPOINT = "sharepoint"
    #: WP-PDI-6: one captured version of a registered Project's document.
    PROJECT_DOCUMENT = "project_document"


#: Each my-pa evidence kind and the opaque identifier kind its `record_id` has.
RECORD_EVIDENCE_ID_KINDS: Final[Mapping[EvidenceKind, IdKind]] = MappingProxyType(
    {
        EvidenceKind.COMMUNICATION_MESSAGE: IdKind.COMMUNICATION_MESSAGE,
        EvidenceKind.MEETING: IdKind.MEETING,
        EvidenceKind.CAPTURE: IdKind.CAPTURE,
        EvidenceKind.CONSTRAINT: IdKind.PROJECT_CONSTRAINT,
        EvidenceKind.KNOWLEDGE_ASSERTION: IdKind.KNOWLEDGE_ASSERTION,
        EvidenceKind.PROJECT_REPORT: IdKind.PROJECT_REPORT_RECORD,
    }
)


class PrepPlatform(StrEnum):
    """The platform that generated a run's prep, derived from the authenticated client."""

    CHATLLM = "chatllm"
    CHATGPT = "chatgpt"
    GROK = "grok"
    CLAUDE = "claude"
    #: A local caller (the CLI or a test): no OAuth client.
    LOCAL = "local"
    #: A remote client the operator has not mapped to a platform.
    OTHER = "other"


#: The platforms an operator may map a client id to.
_MAPPABLE: Final = frozenset(
    {PrepPlatform.CHATLLM, PrepPlatform.CHATGPT, PrepPlatform.GROK, PrepPlatform.CLAUDE}
)


def parse_client_platforms(raw: str) -> Mapping[str, PrepPlatform]:
    """`MY_PA_PREP_CLIENT_PLATFORMS`: comma-separated `platform=oauth_client_id` entries.

    Raises `ValueError` (naming no value) for an unknown platform, a malformed
    entry or a client id listed twice. Empty is no mapping (every remote client
    is `other`).
    """
    mapping: dict[str, PrepPlatform] = {}
    for entry in (part.strip() for part in raw.split(",")):
        if not entry:
            continue
        match = _PLATFORM_ENTRY.match(entry)
        if match is None:
            raise ValueError("a prep client platform entry is platform=client_id")
        try:
            platform = PrepPlatform(match.group(1))
        except ValueError:
            raise ValueError("a prep client platform is chatllm, chatgpt, grok or claude") from None
        if platform not in _MAPPABLE:
            raise ValueError("a prep client platform is chatllm, chatgpt, grok or claude")
        client_id = match.group(2)
        if client_id in mapping:
            raise ValueError("a prep client id is listed once")
        mapping[client_id] = platform
    return MappingProxyType(mapping)


def platform_of_client(
    mapping: Mapping[str, PrepPlatform], authenticated_client_id: str | None
) -> PrepPlatform:
    """The platform of an authenticated client; `local` without one, `other` if unlisted."""
    if authenticated_client_id is None:
        return PrepPlatform.LOCAL
    return mapping.get(authenticated_client_id, PrepPlatform.OTHER)


class PrepField(StrEnum):
    """The closed field tokens a refused prep request names (public `SafeDetail` values)."""

    MEETING_ID = "meeting_id"
    PLAN_ID = "plan_id"
    PLAN_VERSION = "plan_version"
    ITEMS = "items"
    ITEM_KIND = "item_kind"
    ITEM_TITLE = "item_title"
    ITEM_RATIONALE = "item_rationale"
    EXPECTED_DISCUSSION = "expected_discussion"
    EVIDENCE = "evidence"
    EVIDENCE_KIND = "evidence_kind"
    EVIDENCE_ID = "evidence_id"
    SHAREPOINT_URL = "sharepoint_url"
    SHAREPOINT_TITLE = "sharepoint_title"
    SHAREPOINT_DRIVE_ITEM_ID = "sharepoint_drive_item_id"
    SHAREPOINT_LAST_MODIFIED = "sharepoint_last_modified"
    SHAREPOINT_QUERY_ID = "sharepoint_query_id"
    TERMS = "terms"
    BRIEF_MARKDOWN = "brief_markdown"


class PrepInvalidError(ValueError):
    """A prep request refused; `field` is the one closed token naming why."""

    def __init__(self, field: PrepField) -> None:
        super().__init__("prep request refused")
        self.field = field


def _line(value: object, field: PrepField, ceiling: int) -> str:
    """One line of text: 1..`ceiling` code points, nonblank, no control or line break."""
    if not isinstance(value, str) or not 1 <= len(value) <= ceiling or not value.strip():
        raise PrepInvalidError(field)
    if _CONTROL.search(value) or _LINE_BREAK.search(value):
        raise PrepInvalidError(field)
    return value


def _opaque(value: object, kind: IdKind, field: PrepField) -> str:
    if not isinstance(value, str):
        raise PrepInvalidError(field)
    try:
        return validate_identifier(value, kind)
    except InvalidIdentifierError:
        raise PrepInvalidError(field) from None


@dataclass(frozen=True, slots=True)
class EvidenceRef:
    """One evidence ref: a my-pa record (`record_id`) or a SharePoint document."""

    kind: EvidenceKind
    record_id: str | None = None
    url: str | None = None
    drive_item_id: str | None = None
    title: str | None = None
    last_modified: datetime | None = None
    query_id: str | None = None
    project_id: str | None = None
    source_etag: str | None = None
    locator: str | None = None
    drive_id: str | None = None

    @classmethod
    def build(cls, raw: object) -> EvidenceRef:
        """One ref from its untyped JSON object, or `PrepInvalidError` naming the field."""
        if not isinstance(raw, Mapping):
            raise PrepInvalidError(PrepField.EVIDENCE)
        try:
            kind = EvidenceKind(str(raw.get("kind")))
        except ValueError:
            raise PrepInvalidError(PrepField.EVIDENCE_KIND) from None
        if kind is EvidenceKind.PROJECT_DOCUMENT:
            return cls._project_document(raw)
        if kind is not EvidenceKind.SHAREPOINT:
            if set(raw) - {"kind", "record_id"}:
                raise PrepInvalidError(PrepField.EVIDENCE)
            record_id = _opaque(
                raw.get("record_id"), RECORD_EVIDENCE_ID_KINDS[kind], PrepField.EVIDENCE_ID
            )
            return cls(kind=kind, record_id=record_id)
        allowed = {"kind", "url", "drive_item_id", "title", "last_modified", "query_id"}
        if set(raw) - allowed:
            raise PrepInvalidError(PrepField.EVIDENCE)
        url = _line(raw.get("url"), PrepField.SHAREPOINT_URL, MAX_SHAREPOINT_URL_CHARACTERS)
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.netloc or " " in url:
            raise PrepInvalidError(PrepField.SHAREPOINT_URL)
        drive_item_id = raw.get("drive_item_id")
        if drive_item_id is not None:
            drive_item_id = _line(
                drive_item_id,
                PrepField.SHAREPOINT_DRIVE_ITEM_ID,
                MAX_SHAREPOINT_DRIVE_ITEM_ID_CHARACTERS,
            )
        title = raw.get("title")
        if title is not None:
            title = _line(title, PrepField.SHAREPOINT_TITLE, MAX_SHAREPOINT_TITLE_CHARACTERS)
        last_modified = raw.get("last_modified")
        if isinstance(last_modified, str):
            try:
                last_modified = datetime.fromisoformat(last_modified.replace("Z", "+00:00"))
            except ValueError:
                raise PrepInvalidError(PrepField.SHAREPOINT_LAST_MODIFIED) from None
        if last_modified is not None:
            if not isinstance(last_modified, datetime) or last_modified.tzinfo is None:
                raise PrepInvalidError(PrepField.SHAREPOINT_LAST_MODIFIED)
            last_modified = ensure_utc(last_modified)
        query_id = raw.get("query_id")
        if query_id is not None and (
            not isinstance(query_id, str) or _QUERY_ID.match(query_id) is None
        ):
            raise PrepInvalidError(PrepField.SHAREPOINT_QUERY_ID)
        return cls(
            kind=kind,
            url=url,
            drive_item_id=drive_item_id,
            title=title,
            last_modified=last_modified,
            query_id=query_id,
        )

    @classmethod
    def _project_document(cls, raw: Mapping[object, object]) -> EvidenceRef:
        """WP-PDI-6: `{kind, project_id, drive_id, item_id, source_etag, locator?}`."""
        allowed = {"kind", "project_id", "drive_id", "item_id", "source_etag", "locator"}
        if set(raw) - allowed:
            raise PrepInvalidError(PrepField.EVIDENCE)
        project_id = _opaque(raw.get("project_id"), IdKind.PROJECT, PrepField.EVIDENCE_ID)
        drive_id = _line(
            raw.get("drive_id"), PrepField.EVIDENCE, MAX_PROJECT_DOCUMENT_ID_CHARACTERS
        )
        item_id = _line(raw.get("item_id"), PrepField.EVIDENCE, MAX_PROJECT_DOCUMENT_ID_CHARACTERS)
        etag = _line(raw.get("source_etag"), PrepField.EVIDENCE, MAX_PROJECT_DOCUMENT_ID_CHARACTERS)
        locator = raw.get("locator")
        if locator is not None:
            locator = _line(locator, PrepField.EVIDENCE, MAX_PROJECT_DOCUMENT_LOCATOR_CHARACTERS)
        return cls(
            kind=EvidenceKind.PROJECT_DOCUMENT,
            project_id=project_id,
            drive_id=drive_id,
            drive_item_id=item_id,
            source_etag=etag,
            locator=locator,
        )

    def document_version(self) -> tuple[str, str, str, str] | None:
        """WP-PDI-6: `(project, drive, item, eTag)` of a project document ref, else `None`."""
        if self.kind is not EvidenceKind.PROJECT_DOCUMENT:
            return None
        return (
            str(self.project_id),
            str(self.drive_id),
            str(self.drive_item_id),
            str(self.source_etag),
        )

    def document(self) -> dict[str, object]:
        """The canonical JSON object of this ref (absent fields omitted)."""
        if self.kind is EvidenceKind.PROJECT_DOCUMENT:
            found: dict[str, object] = {
                "kind": self.kind.value,
                "project_id": self.project_id,
                "drive_id": self.drive_id,
                "item_id": self.drive_item_id,
                "source_etag": self.source_etag,
            }
            if self.locator is not None:
                found["locator"] = self.locator
            return found
        if self.kind is not EvidenceKind.SHAREPOINT:
            return {"kind": self.kind.value, "record_id": self.record_id}
        document: dict[str, object] = {"kind": self.kind.value, "url": self.url}
        if self.drive_item_id is not None:
            document["drive_item_id"] = self.drive_item_id
        if self.title is not None:
            document["title"] = self.title
        if self.last_modified is not None:
            document["last_modified"] = format_rfc3339(self.last_modified)
        if self.query_id is not None:
            document["query_id"] = self.query_id
        return document


@dataclass(frozen=True, slots=True)
class PrepItemInput:
    """One submitted prep item."""

    kind: PrepItemKind
    title: str
    rationale: str
    expected_discussion: bool
    evidence: tuple[EvidenceRef, ...]

    @classmethod
    def build(cls, raw: object) -> PrepItemInput:
        if not isinstance(raw, Mapping):
            raise PrepInvalidError(PrepField.ITEMS)
        if set(raw) - {"kind", "title", "rationale", "expected_discussion", "evidence"}:
            raise PrepInvalidError(PrepField.ITEMS)
        try:
            kind = PrepItemKind(str(raw.get("kind")))
        except ValueError:
            raise PrepInvalidError(PrepField.ITEM_KIND) from None
        title = _line(raw.get("title"), PrepField.ITEM_TITLE, MAX_ITEM_TITLE_CHARACTERS)
        rationale = raw.get("rationale", "")
        if (
            not isinstance(rationale, str)
            or len(rationale) > MAX_ITEM_RATIONALE_CHARACTERS
            or _CONTROL.search(rationale)
        ):
            raise PrepInvalidError(PrepField.ITEM_RATIONALE)
        expected = raw.get("expected_discussion", True)
        if not isinstance(expected, bool):
            raise PrepInvalidError(PrepField.EXPECTED_DISCUSSION)
        evidence_raw = raw.get("evidence", [])
        if not isinstance(evidence_raw, Sequence) or isinstance(evidence_raw, str | bytes):
            raise PrepInvalidError(PrepField.EVIDENCE)
        if len(evidence_raw) > MAX_EVIDENCE_PER_ITEM:
            raise PrepInvalidError(PrepField.EVIDENCE)
        evidence = tuple(EvidenceRef.build(entry) for entry in evidence_raw)
        if len({json.dumps(ref.document(), sort_keys=True) for ref in evidence}) != len(evidence):
            raise PrepInvalidError(PrepField.EVIDENCE)
        return cls(
            kind=kind,
            title=title,
            rationale=rationale,
            expected_discussion=expected,
            evidence=evidence,
        )

    def document(self) -> dict[str, object]:
        return {
            "kind": self.kind.value,
            "title": self.title,
            "rationale": self.rationale,
            "expected_discussion": self.expected_discussion,
            "evidence": [ref.document() for ref in self.evidence],
        }


@dataclass(frozen=True, slots=True)
class PrepRunRequest:
    """`prep.run.submit`, normalized. The platform and writer are never here."""

    meeting_id: str
    plan_id: str | None
    plan_version: int | None
    items: tuple[PrepItemInput, ...]
    brief_markdown: str | None = None

    @classmethod
    def build(
        cls,
        *,
        meeting_id: object,
        plan_id: object,
        plan_version: object,
        items: object,
        brief_markdown: object = None,
    ) -> PrepRunRequest:
        """The request, or `PrepInvalidError` naming the first bad field."""
        meeting = _opaque(meeting_id, IdKind.MEETING, PrepField.MEETING_ID)
        plan: str | None = None
        version: int | None = None
        if plan_id is not None or plan_version is not None:
            plan = _opaque(plan_id, IdKind.PREP_PLAN, PrepField.PLAN_ID)
            if isinstance(plan_version, bool) or not isinstance(plan_version, int):
                raise PrepInvalidError(PrepField.PLAN_VERSION)
            if plan_version < 1:
                raise PrepInvalidError(PrepField.PLAN_VERSION)
            version = plan_version
        if not isinstance(items, Sequence) or isinstance(items, str | bytes):
            raise PrepInvalidError(PrepField.ITEMS)
        if not 1 <= len(items) <= MAX_PREP_ITEMS:
            raise PrepInvalidError(PrepField.ITEMS)
        built = tuple(PrepItemInput.build(item) for item in items)
        brief: str | None = None
        if brief_markdown is not None:
            brief = _brief(brief_markdown)
        return cls(
            meeting_id=meeting,
            plan_id=plan,
            plan_version=version,
            items=built,
            brief_markdown=brief,
        )

    def manifest_document(self) -> dict[str, object]:
        """The canonical manifest: what the content digest and the rendering read."""
        return {
            "meeting_id": self.meeting_id,
            "plan_id": self.plan_id,
            "plan_version": self.plan_version,
            "items": [item.document() for item in self.items],
            "brief_sha256": self.brief_sha256,
        }

    @property
    def brief_sha256(self) -> str | None:
        """The SHA-256 of `brief_markdown`'s UTF-8 bytes, or `None` without one."""
        if self.brief_markdown is None:
            return None
        return hashlib.sha256(self.brief_markdown.encode("utf-8")).hexdigest()

    @property
    def expected_count(self) -> int:
        """How many items the client expects to be discussed."""
        return sum(1 for item in self.items if item.expected_discussion)

    @property
    def content_sha256(self) -> str:
        """The SHA-256 of the canonical manifest: the run's content identity."""
        canonical = json.dumps(
            self.manifest_document(), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def document_refs(self) -> tuple[tuple[str, str, str, str, str | None], ...]:
        """WP-PDI-6: every cited `(project, drive, item, eTag, locator)`, each once, sorted."""
        found = {
            (*version, ref.locator)
            for item in self.items
            for ref in item.evidence
            if (version := ref.document_version()) is not None
        }
        return tuple(sorted(found, key=lambda ref: (*ref[:4], ref[4] or "")))

    def record_ids(self) -> dict[EvidenceKind, tuple[str, ...]]:
        """Every my-pa record id the manifest cites, by kind, each once, sorted."""
        found: dict[EvidenceKind, set[str]] = {}
        for item in self.items:
            for ref in item.evidence:
                if ref.record_id is not None:
                    found.setdefault(ref.kind, set()).add(ref.record_id)
        return {kind: tuple(sorted(ids)) for kind, ids in sorted(found.items())}


def _brief(value: object) -> str:
    """`brief_markdown`: 1..300,000 code points, nonblank, stored exactly.

    The `validate_meeting_prep_markdown` rule at the brief's own ceiling: the
    footer `render_prep_markdown` adds must still fit the 400,000 prep limit.
    """
    if not isinstance(value, str) or not 1 <= len(value) <= MAX_BRIEF_CHARACTERS:
        raise PrepInvalidError(PrepField.BRIEF_MARKDOWN)
    if all(character.isspace() for character in value):
        raise PrepInvalidError(PrepField.BRIEF_MARKDOWN)
    return value


def _flat(text: str) -> str:
    return _WHITESPACE.sub(" ", text).strip()


def document_citation_key(version: tuple[str, str, str, str]) -> str:
    """WP-PDI-6: the `citations` key a project document ref is rendered by."""
    return "project_document:" + "\x1f".join(version)


def _evidence_line(ref: EvidenceRef, citations: Mapping[str, str]) -> str:
    """One source of an item, as a tag: the page shows its words, never an address or a code."""
    version = ref.document_version()
    if version is not None:
        # WP-PDI-6: the PDI citation (a captured version, never a live read).
        cited = citations.get(document_citation_key(version))
        if cited is None:
            return "Project document" if ref.locator is None else (
                f"Project document, {place_words(_flat(ref.locator))}")  # fmt: skip
        return cited if ref.locator is None else with_place(cited, _flat(ref.locator))
    if ref.kind is not EvidenceKind.SHAREPOINT:
        # WP-CITE: a record is shown by its citation, never its bare id; one the
        # caller could not resolve is named by its kind alone.
        return citations.get(ref.record_id or "") or _KIND_ALONE[ref.kind]
    name = _flat(ref.title) if ref.title is not None else name_in_address(ref.url or "")
    when = None
    if ref.last_modified is not None:
        changed = f"{eastern_time(ref.last_modified)} on {eastern_date(ref.last_modified)}"
        when = f"last changed at {changed}"
    address = escape_field(quote(ref.url or "", safe=_IN_AN_ADDRESS))
    said = file_name_citation(name or "from SharePoint without a name", when)
    return f"[file: {address} | {escape_field(said)}]"


#: What stays as it is in an address; a blank or a bracket would end the tag.
_IN_AN_ADDRESS: Final = ":/?#@!$&'()*+,;=%-._~"
_KIND_ALONE: Final[Mapping[EvidenceKind, str]] = MappingProxyType(
    {
        EvidenceKind.COMMUNICATION_MESSAGE: "An email",
        EvidenceKind.MEETING: "Notes from a meeting",
        EvidenceKind.CAPTURE: "A captured note",
        EvidenceKind.CONSTRAINT: "A constraint",
        EvidenceKind.KNOWLEDGE_ASSERTION: "A recorded fact",
        EvidenceKind.PROJECT_REPORT: "A project report",
    }
)


def render_prep_markdown(
    request: PrepRunRequest,
    *,
    citations: Mapping[str, str] | None = None,
    expected_known: bool = True,
) -> str:
    """The prep text of a run (`prep_render_v3`): the same input, the same bytes.

    With `brief_markdown`, the brief byte for byte, then one footer line:
    `\n\n_Prep run: <n> items, <k> expected to be discussed (prep_render_v3)._`
    -- the items are not appended. Without one, the item list: items in
    submitted order, whitespace inside a rationale or a title collapsed to
    single spaces, nothing else rewritten. WP-CITE (v3): no my-pa id is shown
    bare -- each evidence record is its citation from `citations` (record id to
    ``[id | human]``) and the run and plan are not named by id. The caller
    checks the result against the 400,000 code point prep limit.

    A number that nobody established is not 0: without items the footer says that the items
    were not counted, and with `expected_known=False` that it is not known how many of them
    will be discussed.
    """
    cited: Mapping[str, str] = citations or {}
    if request.brief_markdown is not None:
        if not request.items:
            said = "items not counted"
        elif expected_known:
            said = f"{len(request.items)} items, {request.expected_count} expected to be discussed"
        else:
            said = f"{len(request.items)} items, number expected to be discussed not known"
        footer = f"{RUN_FOOTER_START}{said} ({PREP_RENDER_RULE})._"
        return f"{request.brief_markdown}\n\n{footer}"
    lines = ["# Meeting prep", ""]
    if request.plan_id is not None:
        lines.append(f"From the prep plan, version {request.plan_version}.")
    else:
        lines.append("No plan cited.")
    lines.append(f"{len(request.items)} items, {request.expected_count} expected to be discussed.")
    for ordinal, item in enumerate(request.items, start=1):
        lines.extend(("", f"## {ordinal}. {_flat(item.title)}", ""))
        lines.append(f"- Kind: {item.kind.value.replace('_', ' ')}")
        lines.append(f"- Expected to be discussed: {'yes' if item.expected_discussion else 'no'}")
        if item.rationale.strip():
            lines.append(f"- Why: {_flat(item.rationale)}")
        if item.evidence:
            lines.append("- Evidence:")
            lines.extend(f"  - {_evidence_line(ref, cited)}" for ref in item.evidence)
    lines.extend(("", "_Written by My PA from the items of this prep._", ""))
    return "\n".join(lines)

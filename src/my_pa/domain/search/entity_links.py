"""WP-ELR-1/1b: which entities an indexed source mentions, a registry of exact resolvers.

Pure and standard-library only: nothing here reads a table, calls a model or reads
a clock. It never writes identity data: a link is a derived row beside the vector
index, not an entity fact.

**The framework.** `RESOLVERS` maps a `SemanticSourceKind` to its `KindRule`s (one
or more, ELR-1b): each a `KindResolver` and the `DirectoryScope` it reads (email
keys, person names, or all names). A kind's digest is its one scope's digest, or,
for a kind whose rules read several scopes, a digest of those scopes' digests; it
alone decides when a directory change re-links the kind's sources. The rules'
outputs are unioned (`resolve`): their links merged (one `(entity, role)` keeps the
stronger method) and their counts summed, so one replace per source still writes
exactly the union. A `KindResolver` is
a function from a `SourceInput` (the Principal, the source's id and link version,
its text and/or structured records, as the persistence layer's loader for that
kind read them) and the `EntityDirectory` to a `Resolution` (distinct
`(entity_id, role, method)` links plus closed outcome counts). A resolver composes
the shared exact rules through a `LinkCollector` (`email`, `person_name`), or reads the
directory itself (`EntityDirectory.names`, `entity_types`) for a rule of its own.
Adding a kind is one entry here and, unless its rules read only the indexed text
(`KindRule.reads_index_text`, which the persistence layer loads in batches for
every such kind), one loader entry in
`infrastructure.persistence.entity_links.LOADERS`: the link table admits every
index kind and every role already, and the step and the CLI iterate over
`LINKED_KINDS`, so neither changes.

**The directory** (`EntityDirectory.build`). The mention dictionary (ELR-1b)
reads only values stored as written (`DirectoryEntry.as_written`): display names,
typed names and aliases, never the normalized `canonical_name`. An entity takes
part only while its status is `active`. Its email keys are its `email`
communication methods that are `active` and whose effective window holds `now`
(`effective_from` unset or not after it, `effective_to` unset or after it),
compared case-folded. Its name keys
are its `display_name` and `canonical_name` and its `active` typed names
(`name_exact`) and aliases (`alias_exact`) in their effective window, compared
after NFKC, case folding and whitespace collapsing, nothing else: no accent
stripping, no punctuation folding, no prefix, no edit distance.

**The four resolvers of ELR-1:**

* `communication_message`: each participant address against the email keys, its
  role from the participant field (`PARTICIPANT_ROLES`: `from` and `sender` are
  `sender`, `to` is `recipient`, `cc` and `bcc` are `cc`; `reply_to` names no
  participant of the message and is not linked);
* `meeting`: each attendee not removed, by its normalized email, `organizer` when
  it is the organizer, else `attendee`;
* `meeting_transcript` / `meeting_note`: each distinct utterance speaker label
  (`speaker_labels`, the transcript parser's grammar) against the *person* name
  keys, role `speaker`;
* `standup_item`: the team member against the person name keys, role `member`.

A key that maps to more than one distinct entity is ambiguous: no link, counted
`ambiguous`. A person name of fewer than `MIN_NAME_TOKENS` words never matches (a
first name alone is never enough), whatever an alias says. An unmatched email or
member is `no_match`; an unmatched speaker label is `unresolved_speaker`.

**ELR-1b adds:**

* `constraint` parties (`_parties`, scope `name`): each BIC / Responsible party's
  label against the person *and* organization keys (`entity_mentions.phrase_key`:
  NFKC, case-folded, surrounding punctuation stripped), role `bic` or
  `responsible`, linked only when exactly one active entity holds the key (a person
  key needs `MIN_NAME_TOKENS` tokens). Unmatched: `unresolved_party`. A party
  already bound to an entity (`party_kind` `entity`) is linked only when its label
  resolves by the same rule to that very entity, so the stored method stays
  truthful; otherwise, and for a `principal` party, it is `party_skipped` (no
  method value says "bound upstream", and adding one needs a migration);
* a dictionary **mention** rule (`_mentions`, scope `name`, role `mention`) over the
  text the vector index embeds (`SourceInput.chunks`), under
  `domain.search.entity_mentions`' rules; for transcripts and notes the utterance
  stamps and speaker labels are removed first (the speaker rule links them). At
  most `MENTION_CAP` distinct entities per source (first occurrences); a source
  that hit the cap counts `mention_cap` once. Each distinct ambiguous key counts
  `ambiguous` once per source.

Authors are not linked: task comment authors (`principal`, `assistant`,
`system` plus an opaque principal-side id) and report version authors
(`local_principal`, `remote_client` plus a pseudonym) name the caller, never an
entity, and neither is indexed text. There is no owner entity in the directory,
so a mention of the owner is linked like any other.
"""

from __future__ import annotations

import hashlib
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Final

from my_pa.domain.meeting.transcript import TranscriptFormatError, parse_transcript
from my_pa.domain.search.entity_mentions import (
    MENTION_CAP,
    MENTION_RULES_VERSION,
    MentionIndex,
    key_digest,
    phrase_key,
    phrase_tokens,
    scan,
    strip_speaker_labels,
    text_tokens,
)
from my_pa.domain.search.semantic_sources import SemanticSourceKind

__all__ = [
    "DEFAULT_CONSUMER_ROLES",
    "INDEX_TEXT_KINDS",
    "LINKED_KINDS",
    "LINK_COUNTS",
    "MIN_NAME_TOKENS",
    "PARTICIPANT_ROLES",
    "PARTY_ROLES",
    "RESOLVERS",
    "RESOLVER_VERSION",
    "DirectoryEntry",
    "DirectoryScope",
    "EntityDirectory",
    "EntityLinkRow",
    "EntityLinkSubject",
    "KeyKind",
    "KindCoverage",
    "KindResolver",
    "KindRule",
    "Link",
    "LinkCollector",
    "LinkMethod",
    "LinkPosition",
    "LinkRole",
    "Record",
    "Resolution",
    "SourceInput",
    "StaleSource",
    "name_key",
    "resolve",
    "speaker_labels",
]

#: The rules' version: part of every directory digest, so a rule change re-links.
RESOLVER_VERSION: Final = "entity_links_v1"
#: The fewest words a person name must have to be matched at all.
MIN_NAME_TOKENS: Final = 2

#: The closed count names every pass reports (a resolver may add only these).
LINK_COUNTS: Final = (
    "sources_seen",
    "sources_linked",
    "links_written",
    "ambiguous",
    "unresolved_speaker",
    "no_match",
    "links_removed",
    "unresolved_party",
    "party_skipped",
    "mention_cap",
    "mention_redundant",
    "directory_changed",
)

_ACTIVE: Final = "active"
_PERSON: Final = "person"


class LinkRole(StrEnum):
    """What part the entity plays in the source (the stored CHECK's vocabulary).

    `bic`, `responsible` (constraint parties) and `mention` (the dictionary rule)
    are ELR-1b's. `author` is admitted but produced by no resolver (the module
    docstring says why).
    """

    SENDER = "sender"
    RECIPIENT = "recipient"
    CC = "cc"
    ATTENDEE = "attendee"
    ORGANIZER = "organizer"
    SPEAKER = "speaker"
    MEMBER = "member"
    AUTHOR = "author"
    BIC = "bic"
    RESPONSIBLE = "responsible"
    MENTION = "mention"


class LinkMethod(StrEnum):
    """Which exact rule made the link (the stored CHECK's vocabulary)."""

    EMAIL_EXACT = "email_exact"
    NAME_EXACT = "name_exact"
    ALIAS_EXACT = "alias_exact"


class KeyKind(StrEnum):
    """What one directory row is: an email, a name or an alias of its entity."""

    EMAIL = "email"
    NAME = "name"
    ALIAS = "alias"


#: WP-ELR-2a: the roles a consumer (`knowledge.semantic_search`'s entity filter,
#: `knowledge.entity_links.read`) reads when the caller names none: every role but
#: `mention`. Participant links were verified accurate; about half the mention links
#: sit in distribution lists and digests (weak relevance), so a mention is opt-in.
DEFAULT_CONSUMER_ROLES: Final = tuple(role for role in LinkRole if role is not LinkRole.MENTION)

#: Mail participant field -> role. `reply_to` is absent on purpose (module docstring).
PARTICIPANT_ROLES: Final[Mapping[str, LinkRole]] = MappingProxyType(
    {
        "from": LinkRole.SENDER,
        "sender": LinkRole.SENDER,
        "to": LinkRole.RECIPIENT,
        "cc": LinkRole.CC,
        "bcc": LinkRole.CC,
    }
)

#: Constraint party role (`project_constraint_parties.role`) -> link role.
PARTY_ROLES: Final[Mapping[str, LinkRole]] = MappingProxyType(
    {"bic": LinkRole.BIC, "responsible": LinkRole.RESPONSIBLE}
)

_METHOD: Final[Mapping[KeyKind, LinkMethod]] = MappingProxyType(
    {
        KeyKind.EMAIL: LinkMethod.EMAIL_EXACT,
        KeyKind.NAME: LinkMethod.NAME_EXACT,
        KeyKind.ALIAS: LinkMethod.ALIAS_EXACT,
    }
)

#: A structured record of a source: a column name to its value.
type Record = Mapping[str, str | bool | None]


@dataclass(frozen=True, slots=True)
class DirectoryEntry:
    """One key of one entity as stored, before the activity rules are applied.

    `as_written` is false for a value the system stores normalized rather than as
    a person wrote it (an entity's `canonical_name`: case-folded and stripped of
    diacritics). Such a value is a key of the exact name rules (`names`), but never
    of the mention dictionary: its lower-case spelling would let a one-token
    organization match a common word. `is_display_name` marks the entity's own
    `display_name` (WP-ELR-2b: how a hint names the entity); no rule or digest reads it.
    """

    entity_id: str
    entity_type: str
    entity_status: str
    key_kind: KeyKind
    value: str = field(repr=False)
    state: str = _ACTIVE
    effective_from: datetime | None = None
    effective_to: datetime | None = None
    as_written: bool = True
    is_display_name: bool = False


@dataclass(frozen=True, slots=True)
class SourceInput:
    """One source as its kind's loader read it: free text and/or structured records.

    `records` hold the source's structured mentions, one mapping per row (mail:
    `field`, `address`; meeting: `email`, `organizer`, `removed`; standup item:
    `member`; constraint: `party_role`, `party_kind`, `entity_id`, `label`). `text`
    holds its raw free text (a transcript, a note) for the speaker rule. `chunks`
    hold the text the vector index embeds for it, for the mention rule. None is
    ever logged.
    """

    principal_id: str
    kind: SemanticSourceKind
    source_id: str
    link_version: str = ""
    text: str | None = field(default=None, repr=False)
    records: tuple[Record, ...] = field(default=(), repr=False)
    chunks: tuple[str, ...] = field(default=(), repr=False)


@dataclass(frozen=True, slots=True)
class StaleSource:
    """One indexed source whose links must be (re-)resolved, and its link version.

    `directory_changed` (WP-ELR-2b) is true when the source is listed only because
    the digest of its kind's directory scope moved: it has a state row and its link
    version is unchanged. Not part of equality.
    """

    kind: SemanticSourceKind
    source_id: str
    link_version: str
    directory_changed: bool = field(default=False, compare=False)


@dataclass(frozen=True, slots=True)
class KindCoverage:
    """Counts only: one kind's indexed sources, linked sources and distinct entities,
    and per role `(role, links, distinct entities)`."""

    kind: str
    sources: int
    linked_sources: int
    entities: int
    roles: tuple[tuple[str, int, int], ...] = ()


@dataclass(frozen=True, slots=True)
class EntityLinkSubject:
    """WP-ELR-2a: the entity a link read is about, as the directory holds it."""

    entity_id: str
    display_name: str
    entity_type: str
    status: str


@dataclass(frozen=True, slots=True)
class LinkPosition:
    """WP-ELR-2a: a link row's key in the read's total order.

    Newest source first (`item_time` descending, a source with no time after every
    dated one), then `source_kind`, `source_id` and `role` ascending.
    """

    item_time: datetime | None
    source_kind: str
    source_id: str
    role: str


@dataclass(frozen=True, slots=True)
class EntityLinkRow:
    """WP-ELR-2a: one stored link as the read answers it. `label` is a bounded
    subject or title, or `None` when the kind has none or the caller may not read it."""

    source_kind: str
    source_id: str
    role: str
    method: str
    item_time: datetime | None
    label: str | None = field(default=None, repr=False)

    @property
    def position(self) -> LinkPosition:
        return LinkPosition(self.item_time, self.source_kind, self.source_id, self.role)


@dataclass(frozen=True, slots=True, order=True)
class Link:
    """One derived link: the entity, its role in the source and the rule that made it."""

    entity_id: str
    role: LinkRole
    method: LinkMethod


@dataclass(frozen=True, slots=True)
class Resolution:
    """The links of one source (sorted, distinct) and its closed counts.

    `misses` name, per unlinked outcome, a pseudonym of its normalized key
    (`entity_mentions.key_digest`), for the counts-only coverage report; never
    the key itself.
    """

    links: tuple[Link, ...]
    counts: Mapping[str, int]
    misses: tuple[tuple[str, str], ...] = ()


def _email_key(value: str) -> str:
    return value.strip().casefold()


def name_key(value: str) -> str:
    """A name as compared: NFKC, case-folded, whitespace collapsed. Nothing else."""
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _in_effect(entry: DirectoryEntry, now: datetime) -> bool:
    if entry.state != _ACTIVE or entry.entity_status != _ACTIVE:
        return False
    if entry.effective_from is not None and entry.effective_from > now:
        return False
    return entry.effective_to is None or entry.effective_to > now


class DirectoryScope(StrEnum):
    """The part of the directory a kind's resolver reads, so its digest covers only that.

    A change to a key outside a kind's scope never re-resolves that kind's sources:
    a new email re-links mail and meetings, not transcripts; a new person name the
    reverse. `NAME` (persons and organizations, tokenised as the mention rule
    reads them, with the stored spelling of every one-token key) is ELR-1b's:
    constraint parties and mentions.
    """

    EMAIL = "email"
    PERSON_NAME = "person_name"
    NAME = "name"


@dataclass(frozen=True, slots=True)
class EntityDirectory:
    """The active keys: email -> entities, name -> {entity: method}, entity -> type,
    the mention dictionary, and one digest per `DirectoryScope`."""

    emails: Mapping[str, frozenset[str]]
    names: Mapping[str, Mapping[str, LinkMethod]]
    entity_types: Mapping[str, str]
    digests: Mapping[DirectoryScope, str]
    mentions: MentionIndex

    @classmethod
    def build(
        cls,
        entries: Iterable[DirectoryEntry],
        now: datetime,
        mention_exclude: frozenset[str] = frozenset(),
    ) -> EntityDirectory:
        """The active directory. `mention_exclude` names entities (the owner, the
        project's own name) that no text mention links to; their emails, names and
        aliases still resolve by exact participant rules."""
        emails: dict[str, set[str]] = {}
        names: dict[str, dict[str, LinkMethod]] = {}
        types: dict[str, str] = {}
        spelled: list[tuple[str, str, str, str]] = []
        for entry in entries:
            if not _in_effect(entry, now) or not entry.value.strip():
                continue
            types[entry.entity_id] = entry.entity_type
            if entry.key_kind is KeyKind.EMAIL:
                emails.setdefault(_email_key(entry.value), set()).add(entry.entity_id)
                continue
            if entry.as_written and entry.entity_id not in mention_exclude:
                spelled.append(
                    (entry.entity_id, entry.entity_type, entry.value, _METHOD[entry.key_kind].value)
                )
            held = names.setdefault(name_key(entry.value), {})
            # A name and an alias of one entity: the name is the stronger rule.
            if held.get(entry.entity_id) is not LinkMethod.NAME_EXACT:
                held[entry.entity_id] = _METHOD[entry.key_kind]
        mentions = MentionIndex.build(spelled, strongest=LinkMethod.NAME_EXACT.value)
        return cls(
            emails=MappingProxyType({k: frozenset(v) for k, v in emails.items()}),
            names=MappingProxyType({k: MappingProxyType(v) for k, v in names.items()}),
            entity_types=MappingProxyType(types),
            digests=MappingProxyType(
                {
                    DirectoryScope.EMAIL: _email_digest(emails),
                    DirectoryScope.PERSON_NAME: _name_digest(names, types, persons_only=True),
                    DirectoryScope.NAME: _mention_digest(mentions),
                }
            ),
            mentions=mentions,
        )

    def digest_for(self, kind: SemanticSourceKind) -> str:
        """The digest of the scope(s) `kind`'s registered rules read.

        One scope: that scope's digest, unchanged from ELR-1. Several: a digest of
        each scope's name and digest, so a change in any of them moves it.
        """
        scopes = tuple(dict.fromkeys(rule.scope for rule in RESOLVERS[kind]))
        if len(scopes) == 1:
            return self.digests[scopes[0]]
        digest = hashlib.sha256(f"{RESOLVER_VERSION}\x1ecombined".encode())
        for scope in scopes:
            digest.update(f"\x1e{scope}\x1f{self.digests[scope]}".encode())
        return digest.hexdigest()


def _email_digest(emails: Mapping[str, set[str]]) -> str:
    digest = hashlib.sha256(f"{RESOLVER_VERSION}\x1e{DirectoryScope.EMAIL}".encode())
    for key in sorted(emails):
        digest.update(f"\x1e{key}\x1f{','.join(sorted(emails[key]))}".encode())
    return digest.hexdigest()


def _name_digest(
    names: Mapping[str, Mapping[str, LinkMethod]],
    types: Mapping[str, str],
    *,
    persons_only: bool,
) -> str:
    scope = DirectoryScope.PERSON_NAME if persons_only else DirectoryScope.NAME
    digest = hashlib.sha256(f"{RESOLVER_VERSION}\x1e{scope}".encode())
    for key in sorted(names):
        held = sorted(
            f"{entity}={types.get(entity, '')}={method.value}"
            for entity, method in names[key].items()
            if not persons_only or types.get(entity) == _PERSON
        )
        if held:
            digest.update(f"\x1e{key}\x1f{','.join(held)}".encode())
    return digest.hexdigest()


def _mention_digest(index: MentionIndex) -> str:
    """The `name` scope: every tokenised key of every person and organization, its
    holders' types and methods, and the stored spellings of one-token keys (the
    case-sensitive organization rule reads them)."""
    digest = hashlib.sha256(
        f"{RESOLVER_VERSION}\x1e{DirectoryScope.NAME}\x1e{MENTION_RULES_VERSION}".encode()
    )
    for key in sorted(index.keys):
        held = sorted(
            f"{entity}={index.entity_types.get(entity, '')}={method}"
            for entity, method in index.keys[key].items()
        )
        spellings = ",".join(sorted(index.spellings.get(key, ())))
        digest.update(f"\x1e{key}\x1f{','.join(held)}\x1f{spellings}".encode())
    return digest.hexdigest()


class LinkCollector:
    """The shared exact rules a resolver composes, and its links and counts so far."""

    def __init__(self, directory: EntityDirectory) -> None:
        self.directory = directory
        self._links: dict[tuple[str, LinkRole], LinkMethod] = {}
        self.counts: Counter[str] = Counter()
        self._misses: list[tuple[str, str]] = []

    def miss(self, outcome: str, key: str) -> None:
        """Count one unlinked outcome, remembering only a pseudonym of its key."""
        self.counts[outcome] += 1
        self._misses.append((outcome, key_digest(key)))

    def add(self, entity_id: str, role: LinkRole, method: LinkMethod) -> None:
        """One link; the same entity and role twice keeps the stronger method."""
        held = self._links.get((entity_id, role))
        if held is None or (held is LinkMethod.ALIAS_EXACT and method is LinkMethod.NAME_EXACT):
            self._links[(entity_id, role)] = method

    def email(self, address: str | None, role: LinkRole) -> None:
        """Link the one entity whose active email is `address` (case-folded)."""
        hits = self.directory.emails.get(_email_key(address)) if address else None
        if not hits:
            self.counts["no_match"] += 1
        elif len(hits) > 1:
            self.counts["ambiguous"] += 1
        else:
            (entity_id,) = hits
            self.add(entity_id, role, LinkMethod.EMAIL_EXACT)

    def person_name(self, label: str, role: LinkRole, *, unmatched: str = "no_match") -> None:
        """Link the one active person whose name or alias is exactly `label`.

        A label of fewer than `MIN_NAME_TOKENS` words never matches.
        """
        key = name_key(label)
        hits: dict[str, LinkMethod] = {}
        if len(key.split()) >= MIN_NAME_TOKENS:
            held = self.directory.names.get(key, {})
            hits = {e: m for e, m in held.items() if self.directory.entity_types.get(e) == _PERSON}
        if not hits:
            self.miss(unmatched, key)
        elif len(hits) > 1:
            self.miss("ambiguous", key)
        else:
            ((entity_id, method),) = hits.items()
            self.add(entity_id, role, method)

    def party(self, label: str) -> tuple[str, LinkMethod] | None:
        """The one active person or organization a party label names exactly, else
        `None` after counting `ambiguous` or `unresolved_party`.

        The label's `phrase_key` against every tokenised key; a person needs at
        least `MIN_NAME_TOKENS` tokens, an organization any.
        """
        key = phrase_key(label)
        width = len(phrase_tokens(label))
        held = self.directory.mentions.keys.get(key, {}) if key else {}
        types = self.directory.mentions.entity_types
        eligible = [e for e in held if types.get(e) != _PERSON or width >= MIN_NAME_TOKENS]
        if not eligible:
            self.miss("unresolved_party", key)
            return None
        if len(held) > 1:
            self.miss("ambiguous", key)
            return None
        ((entity_id, method),) = held.items()
        return entity_id, LinkMethod(method)

    def resolution(self) -> Resolution:
        links = tuple(sorted(Link(e, r, m) for (e, r), m in self._links.items()))
        return Resolution(
            links=links,
            counts=MappingProxyType(dict(self.counts)),
            misses=tuple(self._misses),
        )


#: One kind's rule: its loaded input and the directory to its links and counts.
type KindResolver = Callable[[SourceInput, EntityDirectory], Resolution]


@dataclass(frozen=True, slots=True)
class KindRule:
    """One rule of a registered kind: its resolver, the directory scope it reads, and
    whether it reads the indexed text (`SourceInput.chunks`) rather than a loader's
    records or raw text."""

    resolver: KindResolver
    scope: DirectoryScope
    reads_index_text: bool = False


def speaker_labels(text: str | None) -> tuple[str, ...]:
    """The distinct utterance speaker labels of a transcript or note, in first-seen order.

    The transcript parser's grammar (`domain.meeting.transcript.parse_transcript`);
    a text it refuses (no stamped utterance) has no speaker.
    """
    if not text:
        return ()
    try:
        parsed = parse_transcript(text)
    except TranscriptFormatError:
        return ()
    seen: dict[str, None] = {}
    for utterance in parsed.utterances:
        if utterance.speaker:
            seen.setdefault(utterance.speaker, None)
    return tuple(seen)


def _text(record: Record, key: str) -> str | None:
    value = record.get(key)
    return value if isinstance(value, str) else None


def _mail(source: SourceInput, directory: EntityDirectory) -> Resolution:
    collect = LinkCollector(directory)
    pairs: set[tuple[str, LinkRole]] = set()
    for record in source.records:
        role = PARTICIPANT_ROLES.get(_text(record, "field") or "")
        address = _text(record, "address")
        if role is not None and address:
            pairs.add((_email_key(address), role))
    for address, role in sorted(pairs):
        collect.email(address, role)
    return collect.resolution()


def _meeting(source: SourceInput, directory: EntityDirectory) -> Resolution:
    collect = LinkCollector(directory)
    seen: set[tuple[str, LinkRole]] = set()
    for record in source.records:
        if record.get("removed") is True:
            continue
        role = LinkRole.ORGANIZER if record.get("organizer") is True else LinkRole.ATTENDEE
        raw = _text(record, "email")
        email = _email_key(raw) if raw else None
        if email is not None:
            if (email, role) in seen:
                continue
            seen.add((email, role))
        collect.email(email, role)
    return collect.resolution()


def _speakers(source: SourceInput, directory: EntityDirectory) -> Resolution:
    collect = LinkCollector(directory)
    labels = dict.fromkeys(name_key(s) for s in speaker_labels(source.text) if s.strip())
    for label in labels:
        collect.person_name(label, LinkRole.SPEAKER, unmatched="unresolved_speaker")
    return collect.resolution()


def _members(source: SourceInput, directory: EntityDirectory) -> Resolution:
    collect = LinkCollector(directory)
    members = (_text(record, "member") for record in source.records)
    for member in dict.fromkeys(name_key(m) for m in members if m and m.strip()):
        collect.person_name(member, LinkRole.MEMBER)
    return collect.resolution()


def _parties(source: SourceInput, directory: EntityDirectory) -> Resolution:
    """Constraint BIC / Responsible parties by exact label (module docstring)."""
    collect = LinkCollector(directory)
    seen: set[tuple[LinkRole, str, str, str]] = set()
    for record in source.records:
        role = PARTY_ROLES.get(_text(record, "party_role") or "")
        if role is None:
            continue
        kind = _text(record, "party_kind") or ""
        bound = _text(record, "entity_id") or ""
        label = _text(record, "label") or ""
        if (role, kind, bound, phrase_key(label)) in seen:
            continue
        seen.add((role, kind, bound, phrase_key(label)))
        if kind == "principal" or (kind == "entity" and not label.strip()):
            collect.counts["party_skipped"] += 1
            continue
        hit = collect.party(label)
        if hit is None:
            continue
        entity_id, method = hit
        if kind == "entity" and entity_id != bound:
            collect.counts["party_skipped"] += 1
            continue
        collect.add(entity_id, role, method)
    return collect.resolution()


def _mention_resolver(*, spoken: bool) -> KindResolver:
    """The dictionary mention rule over the indexed text; `spoken` first removes
    utterance stamps and speaker labels."""

    def mentions(source: SourceInput, directory: EntityDirectory) -> Resolution:
        collect = LinkCollector(directory)
        linked: dict[str, None] = {}
        ambiguous: dict[str, None] = {}
        capped = False
        for chunk in source.chunks:
            segments = strip_speaker_labels(chunk) if spoken else (chunk,)
            for segment in segments:
                for hit in scan(text_tokens(segment), directory.mentions):
                    if hit.entity_id is None:
                        ambiguous.setdefault(hit.key, None)
                        continue
                    if hit.entity_id not in linked and len(linked) >= MENTION_CAP:
                        capped = True
                        continue
                    linked.setdefault(hit.entity_id, None)
                    collect.add(hit.entity_id, LinkRole.MENTION, LinkMethod(hit.method))
        for key in ambiguous:
            collect.miss("ambiguous", key)
        if capped:
            collect.counts["mention_cap"] += 1
        return collect.resolution()

    return mentions


_MENTIONS: Final = KindRule(_mention_resolver(spoken=False), DirectoryScope.NAME, True)
_SPOKEN_MENTIONS: Final = KindRule(_mention_resolver(spoken=True), DirectoryScope.NAME, True)
_SPEAKERS: Final = KindRule(_speakers, DirectoryScope.PERSON_NAME)

#: The resolver registry: each linked kind's rules, unioned (module docstring).
RESOLVERS: Final[Mapping[SemanticSourceKind, tuple[KindRule, ...]]] = MappingProxyType(
    {
        SemanticSourceKind.COMMUNICATION_MESSAGE: (
            KindRule(_mail, DirectoryScope.EMAIL),
            _MENTIONS,
        ),
        SemanticSourceKind.MEETING: (KindRule(_meeting, DirectoryScope.EMAIL), _MENTIONS),
        SemanticSourceKind.MEETING_NOTE: (_SPEAKERS, _SPOKEN_MENTIONS),
        SemanticSourceKind.MEETING_PREP: (_MENTIONS,),
        SemanticSourceKind.MEETING_TRANSCRIPT: (_SPEAKERS, _SPOKEN_MENTIONS),
        SemanticSourceKind.CONSTRAINT: (KindRule(_parties, DirectoryScope.NAME), _MENTIONS),
        SemanticSourceKind.TASK: (_MENTIONS,),
        SemanticSourceKind.CAPTURE: (_MENTIONS,),
        SemanticSourceKind.KNOWLEDGE_ASSERTION: (_MENTIONS,),
        SemanticSourceKind.INTELLIGENCE_ARTIFACT: (_MENTIONS,),
        SemanticSourceKind.SCHEDULE_ACTIVITY: (_MENTIONS,),
        SemanticSourceKind.STANDUP_ITEM: (KindRule(_members, DirectoryScope.PERSON_NAME),),
    }
)

#: The kinds that carry links, in the stored vocabulary's order.
LINKED_KINDS: Final = tuple(kind for kind in SemanticSourceKind if kind in RESOLVERS)
#: The kinds one of whose rules reads the indexed text (`SourceInput.chunks`).
INDEX_TEXT_KINDS: Final = frozenset(
    kind for kind, rules in RESOLVERS.items() if any(rule.reads_index_text for rule in rules)
)


def resolve(source: SourceInput, directory: EntityDirectory) -> Resolution:
    """The union of the links one source makes under its kind's registered rules.

    One `(entity, role)` found by two rules keeps the stronger method; the counts
    and misses are summed.
    """
    rules = RESOLVERS.get(source.kind)
    if rules is None:
        raise ValueError(f"source kind {source.kind.value} carries no entity links")
    if len(rules) == 1:
        return rules[0].resolver(source, directory)
    collect = LinkCollector(directory)
    misses: list[tuple[str, str]] = []
    for rule in rules:
        part = rule.resolver(source, directory)
        for link in part.links:
            collect.add(link.entity_id, link.role, link.method)
        collect.counts.update(part.counts)
        misses.extend(part.misses)
    merged = collect.resolution()
    links, redundant = _without_redundant_mentions(merged.links)
    counts = dict(merged.counts)
    if redundant:
        counts["mention_redundant"] = redundant
    return Resolution(links=links, counts=MappingProxyType(counts), misses=tuple(misses))


def _without_redundant_mentions(links: tuple[Link, ...]) -> tuple[tuple[Link, ...], int]:
    """Drop a mention of an entity the source already links by a participant role
    (sender, recipient, attendee, speaker, member, party): the stronger link says more."""
    participants = {link.entity_id for link in links if link.role is not LinkRole.MENTION}
    kept = tuple(
        link
        for link in links
        if link.role is not LinkRole.MENTION or link.entity_id not in participants
    )
    return kept, len(links) - len(kept)

"""WP-ELR-1: which entities an indexed source mentions, a registry of exact resolvers.

Pure and standard-library only: nothing here reads a table, calls a model or reads
a clock. It never writes identity data: a link is a derived row beside the vector
index, not an entity fact.

**The framework.** `RESOLVERS` maps a `SemanticSourceKind` to one `KindRule`: a
`KindResolver` and the `DirectoryScope` it reads (email keys, person names, or
all names), whose digest alone decides when a directory change re-links the
kind's sources. A `KindResolver` is
a function from a `SourceInput` (the Principal, the source's id and link version,
its text and/or structured records, as the persistence layer's loader for that
kind read them) and the `EntityDirectory` to a `Resolution` (distinct
`(entity_id, role, method)` links plus closed outcome counts). A resolver composes
the shared exact rules through a `LinkCollector` (`email`, `person_name`), or reads the
directory itself (`EntityDirectory.names`, `entity_types`) for a rule of its own.
Adding a kind is one entry here and one loader entry in
`infrastructure.persistence.entity_links.LOADERS`: the link table admits every
index kind and every role already, and the step and the CLI iterate over
`LINKED_KINDS`, so neither changes.

**The directory** (`EntityDirectory.build`). An entity takes part only while its
status is `active`. Its email keys are its `email` communication methods that are
`active` and whose effective window holds `now` (`effective_from` unset or not
after it, `effective_to` unset or after it), compared case-folded. Its name keys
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
from my_pa.domain.search.semantic_sources import SemanticSourceKind

__all__ = [
    "LINKED_KINDS",
    "LINK_COUNTS",
    "MIN_NAME_TOKENS",
    "PARTICIPANT_ROLES",
    "RESOLVERS",
    "RESOLVER_VERSION",
    "DirectoryEntry",
    "DirectoryScope",
    "EntityDirectory",
    "KeyKind",
    "KindCoverage",
    "KindResolver",
    "KindRule",
    "Link",
    "LinkCollector",
    "LinkMethod",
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
)

_ACTIVE: Final = "active"
_PERSON: Final = "person"


class LinkRole(StrEnum):
    """What part the entity plays in the source (the stored CHECK's vocabulary).

    `author`, `bic`, `responsible` and `mention` are admitted for ELR-1b's
    resolvers (constraint parties, comment and report authors, dictionary
    mentions); no ELR-1 resolver produces them.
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
    """One key of one entity as stored, before the activity rules are applied."""

    entity_id: str
    entity_type: str
    entity_status: str
    key_kind: KeyKind
    value: str = field(repr=False)
    state: str = _ACTIVE
    effective_from: datetime | None = None
    effective_to: datetime | None = None


@dataclass(frozen=True, slots=True)
class SourceInput:
    """One source as its kind's loader read it: free text and/or structured records.

    `records` hold the source's structured mentions, one mapping per row (mail:
    `field`, `address`; meeting: `email`, `organizer`, `removed`; standup item:
    `member`). `text` holds its free text (a transcript, a note). Neither is ever
    logged.
    """

    principal_id: str
    kind: SemanticSourceKind
    source_id: str
    link_version: str = ""
    text: str | None = field(default=None, repr=False)
    records: tuple[Record, ...] = field(default=(), repr=False)


@dataclass(frozen=True, slots=True)
class StaleSource:
    """One indexed source whose links must be (re-)resolved, and its link version."""

    kind: SemanticSourceKind
    source_id: str
    link_version: str


@dataclass(frozen=True, slots=True)
class KindCoverage:
    """Counts only: one kind's indexed sources, linked sources and distinct entities."""

    kind: str
    sources: int
    linked_sources: int
    entities: int


@dataclass(frozen=True, slots=True, order=True)
class Link:
    """One derived link: the entity, its role in the source and the rule that made it."""

    entity_id: str
    role: LinkRole
    method: LinkMethod


@dataclass(frozen=True, slots=True)
class Resolution:
    """The links of one source (sorted, distinct) and its closed counts."""

    links: tuple[Link, ...]
    counts: Mapping[str, int]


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
    reverse. `NAME` (persons and organizations) is for ELR-1b's mention resolver.
    """

    EMAIL = "email"
    PERSON_NAME = "person_name"
    NAME = "name"


@dataclass(frozen=True, slots=True)
class EntityDirectory:
    """The active keys: email -> entities, name -> {entity: method}, entity -> type,
    and one digest per `DirectoryScope`."""

    emails: Mapping[str, frozenset[str]]
    names: Mapping[str, Mapping[str, LinkMethod]]
    entity_types: Mapping[str, str]
    digests: Mapping[DirectoryScope, str]

    @classmethod
    def build(cls, entries: Iterable[DirectoryEntry], now: datetime) -> EntityDirectory:
        emails: dict[str, set[str]] = {}
        names: dict[str, dict[str, LinkMethod]] = {}
        types: dict[str, str] = {}
        for entry in entries:
            if not _in_effect(entry, now) or not entry.value.strip():
                continue
            types[entry.entity_id] = entry.entity_type
            if entry.key_kind is KeyKind.EMAIL:
                emails.setdefault(_email_key(entry.value), set()).add(entry.entity_id)
                continue
            held = names.setdefault(name_key(entry.value), {})
            # A name and an alias of one entity: the name is the stronger rule.
            if held.get(entry.entity_id) is not LinkMethod.NAME_EXACT:
                held[entry.entity_id] = _METHOD[entry.key_kind]
        return cls(
            emails=MappingProxyType({k: frozenset(v) for k, v in emails.items()}),
            names=MappingProxyType({k: MappingProxyType(v) for k, v in names.items()}),
            entity_types=MappingProxyType(types),
            digests=MappingProxyType(
                {
                    DirectoryScope.EMAIL: _email_digest(emails),
                    DirectoryScope.PERSON_NAME: _name_digest(names, types, persons_only=True),
                    DirectoryScope.NAME: _name_digest(names, types, persons_only=False),
                }
            ),
        )

    def digest_for(self, kind: SemanticSourceKind) -> str:
        """The digest of the scope `kind`'s registered resolver reads."""
        return self.digests[RESOLVERS[kind].scope]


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


class LinkCollector:
    """The shared exact rules a resolver composes, and its links and counts so far."""

    def __init__(self, directory: EntityDirectory) -> None:
        self.directory = directory
        self._links: dict[tuple[str, LinkRole], LinkMethod] = {}
        self.counts: Counter[str] = Counter()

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
            self.counts[unmatched] += 1
        elif len(hits) > 1:
            self.counts["ambiguous"] += 1
        else:
            ((entity_id, method),) = hits.items()
            self.add(entity_id, role, method)

    def resolution(self) -> Resolution:
        links = tuple(sorted(Link(e, r, m) for (e, r), m in self._links.items()))
        return Resolution(links=links, counts=MappingProxyType(dict(self.counts)))


#: One kind's rule: its loaded input and the directory to its links and counts.
type KindResolver = Callable[[SourceInput, EntityDirectory], Resolution]


@dataclass(frozen=True, slots=True)
class KindRule:
    """A registered kind: its resolver and the directory scope that resolver reads."""

    resolver: KindResolver
    scope: DirectoryScope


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


#: The resolver registry: one rule per linked kind (module docstring).
RESOLVERS: Final[Mapping[SemanticSourceKind, KindRule]] = MappingProxyType(
    {
        SemanticSourceKind.COMMUNICATION_MESSAGE: KindRule(_mail, DirectoryScope.EMAIL),
        SemanticSourceKind.MEETING: KindRule(_meeting, DirectoryScope.EMAIL),
        SemanticSourceKind.MEETING_TRANSCRIPT: KindRule(_speakers, DirectoryScope.PERSON_NAME),
        SemanticSourceKind.MEETING_NOTE: KindRule(_speakers, DirectoryScope.PERSON_NAME),
        SemanticSourceKind.STANDUP_ITEM: KindRule(_members, DirectoryScope.PERSON_NAME),
    }
)

#: The kinds that carry links, in the stored vocabulary's order.
LINKED_KINDS: Final = tuple(kind for kind in SemanticSourceKind if kind in RESOLVERS)


def resolve(source: SourceInput, directory: EntityDirectory) -> Resolution:
    """The links one source makes under its kind's registered resolver."""
    rule = RESOLVERS.get(source.kind)
    if rule is None:
        raise ValueError(f"source kind {source.kind.value} carries no entity links")
    return rule.resolver(source, directory)

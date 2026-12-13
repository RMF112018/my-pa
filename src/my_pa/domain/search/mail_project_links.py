"""WP-MPL: which Projects a mail message belongs to, by deterministic rules.

Pure and standard-library only: nothing here reads a table, calls a model or reads
a clock. A link is a derived row (`knowledge.communication_project_links`), never
the source of truth: deletable and rebuildable from the mail, the Projects, the
title-rule signals and the participations.

**Methods and tiers.** A lower tier is a stronger link. Every method the pass
derives is *deterministic* (tier `1`..`DETERMINISTIC_MAX_TIER`):

* `number_subject` (tier 1): the subject holds a Project's number token
  (`knowledge.projects.project_number`, or an alias shaped like one), as a whole
  token (`token_pattern`), case-insensitive;
* `title_rule` (tier 2): an undismissed title-rule `match` signal of the Project
  on the message or on another message of its conversation (exactly
  `constraint_signals._linking_signals`, which the store reuses);
* `number_body` (tier 2): the stored body-derived `search_text` holds the token
  (body text quotes earlier mail, so it ranks below the subject);
* `participant` (tier 3): a sender or recipient other than the owner with a
  current participation in the Project (exactly
  `constraint_signals._participant_projects`, which the store reuses);
* `conversation` (tier 4): a message no rule above links inherits the Project of
  the *other* messages of its conversation, only from their tier 1-2 links (number
  and title rules; a participant link never stamps a thread) and only when those
  name one and the same Project (`derive`); a conversation whose tier 1-2 links
  disagree propagates nothing and its unlinked messages are counted `conflicted`.

Tiers `SUGGESTED_TIER` and above are reserved for model-suggested links (a later
phase): such rows never decide a chunk's Project (`chunk_project` reads only the
deterministic tiers) and the deterministic pass never writes nor deletes them
(`DETERMINISTIC_METHODS` is the set it owns). A method is validated by shape
(`METHOD_SHAPE`, mirrored by the table's CHECK), not by a closed SQL set, so a new
method needs a `RULES_VERSION` bump and no schema change.

**Number tokens** (`project_tokens`): a Project's `project_number` when it is shaped
like a number (`is_number_token`: 4 to 64 characters of letters, digits, `.` and
`-`, at least one digit, starting and ending with a letter or digit; a digit-only
number needs `MIN_DIGIT_ONLY_TOKEN` digits, so a year or a count such as `2025` is
never one), and each alias shaped like a project number (`is_alias_token`: a number
token with at least one letter and at least `MIN_ALIAS_DIGITS` digits, such as
`N302602` or `BPC-2026-01107`). So `Phase-2`, `Lot-12`, `Tower-3` and `2025.12` are
never matched as aliases, and a digit-only token counts only as a `project_number`.
Name aliases ("Residences") are never matched: they are not exact evidence. A token
that two Projects claim is ambiguous and dropped.

**Storable rows** (`is_storable`): a link is written only when its method, tier and
evidence satisfy the table's CHECKs; the pass drops (and counts) any other.

**The Project filter** (`filter_projects`): a message is found under a Project only
when that Project is among its strongest deterministic tier's Projects (all of them
when several share that tier). A participant link (tier 3) is a hint since `mpl-v2`:
it is stored and visible with its method but never decides, so a message linked only
by participants is found under no Project (a subcontractor on a dozen Projects says
nothing about which one a mail is about; reviewed precision of the rule was ~43%).

**Evidence** is a descriptor, never text: `tok:<16 hex>` (a SHA-256 prefix of the
lower-cased token), `sig:<signal id>`, `ppt:<participation id>` or
`msg:<message id>` (the conversation source), the smallest one when several apply.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

__all__ = [
    "COUNT_NAMES",
    "DETERMINISTIC_MAX_TIER",
    "DETERMINISTIC_METHODS",
    "EVIDENCE_SHAPE",
    "METHOD_SHAPE",
    "METHOD_TIERS",
    "MIN_ALIAS_DIGITS",
    "MIN_DIGIT_ONLY_TOKEN",
    "PARTICIPANT_TIER",
    "PROPAGATING_MAX_TIER",
    "RULES_VERSION",
    "SUGGESTED_TIER",
    "Derivation",
    "Hit",
    "Link",
    "LinkMethod",
    "MessageFact",
    "ProjectKeys",
    "chunk_project",
    "decides",
    "derive",
    "evidence_for_token",
    "filter_projects",
    "is_alias_token",
    "is_number_token",
    "is_storable",
    "project_tokens",
    "token_pattern",
]

#: The rules' version, stored on every row: a change re-derives every row.
RULES_VERSION: Final = "mpl-v2"

#: The weakest tier a deterministic rule writes; only these tiers project to a chunk.
DETERMINISTIC_MAX_TIER: Final = 4
#: The first tier of model-suggested links (reserved; never projected to a chunk).
SUGGESTED_TIER: Final = 8
#: The weakest tier the table admits.
MAX_TIER: Final = 9

#: A method's shape (the table's CHECK holds the same expression).
METHOD_SHAPE: Final = r"^[a-z][a-z0-9_]{2,39}$"
#: An evidence descriptor's shape: a short kind prefix and an opaque reference.
EVIDENCE_SHAPE: Final = r"^[a-z]{2,8}:[A-Za-z0-9_]{1,128}$"


class LinkMethod(StrEnum):
    """The deterministic methods of `RULES_VERSION` (module docstring)."""

    NUMBER_SUBJECT = "number_subject"
    TITLE_RULE = "title_rule"
    NUMBER_BODY = "number_body"
    PARTICIPANT = "participant"
    CONVERSATION = "conversation"


METHOD_TIERS: Final[Mapping[LinkMethod, int]] = {
    LinkMethod.NUMBER_SUBJECT: 1,
    LinkMethod.TITLE_RULE: 2,
    LinkMethod.NUMBER_BODY: 2,
    LinkMethod.PARTICIPANT: 3,
    LinkMethod.CONVERSATION: 4,
}

#: The participant method's tier. Since `mpl-v2` a participant link is a *hint*: it is
#: stored and visible with its method, but it never decides a Project (no chunk Project,
#: no Project-filter admission). Reviewed precision of the participant rule was about
#: 43% against about 99% for the number rules (WP-MPL review SCI-PLAT-S04-MPL-R01).
PARTICIPANT_TIER: Final = METHOD_TIERS[LinkMethod.PARTICIPANT]

#: The methods the deterministic pass owns: it writes and deletes rows of these only.
DETERMINISTIC_METHODS: Final = frozenset(method.value for method in LinkMethod)

#: Every count `derive` reports (the pass adds its write and budget counts).
COUNT_NAMES: Final = (
    "messages",
    "messages_linked",
    "links",
    "ambiguous",
    "conflicted",
    "unlinked",
    *(f"method_{method.value}" for method in LinkMethod),
)

_NUMBER_TOKEN: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9.\-]{2,62}[A-Za-z0-9]")
_DIGIT: Final = re.compile(r"[0-9]")
_LETTER: Final = re.compile(r"[A-Za-z]")
_METHOD: Final = re.compile(METHOD_SHAPE)
_EVIDENCE: Final = re.compile(EVIDENCE_SHAPE)
#: The fewest digits an alias needs to count as a project number ("N302602": 6).
MIN_ALIAS_DIGITS: Final = 4
#: A digit-only token shorter than this is a year or a count ("2025", "1000"), not a number.
MIN_DIGIT_ONLY_TOKEN: Final = 6
#: The strongest tier a conversation link propagates from (the number and title rules).
PROPAGATING_MAX_TIER: Final = 2
#: The token boundary: no letter or digit immediately before or after (lookarounds, so
#: two tokens one separator apart are both found by one global match).
_EDGE_BEFORE: Final = "(?<![A-Za-z0-9])"
_EDGE_AFTER: Final = "(?![A-Za-z0-9])"


@dataclass(frozen=True, slots=True)
class ProjectKeys:
    """One Project's number and aliases, as stored."""

    project_id: str
    project_number: str | None
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class MessageFact:
    """One message the pass considers: its id and conversation (no text)."""

    message_id: str
    conversation_id: str | None


@dataclass(frozen=True, slots=True)
class Hit:
    """One rule's finding: `message_id` belongs to `project_id` by `method`."""

    message_id: str
    project_id: str
    method: LinkMethod
    evidence: str


@dataclass(frozen=True, slots=True)
class Link:
    """One derived row (`tier` from `METHOD_TIERS`)."""

    message_id: str
    project_id: str
    method: str
    tier: int
    evidence: str


@dataclass(frozen=True, slots=True)
class Derivation:
    """The links of one pass and its closed counts."""

    links: tuple[Link, ...]
    counts: Mapping[str, int]


def is_number_token(value: str) -> bool:
    """Whether `value` is shaped like a project number (module docstring)."""
    if not _NUMBER_TOKEN.fullmatch(value) or not _DIGIT.search(value):
        return False
    return not value.isdigit() or len(value) >= MIN_DIGIT_ONLY_TOKEN


def is_alias_token(value: str) -> bool:
    """Whether an alias is shaped like a project number (module docstring): a number
    token with a letter and at least `MIN_ALIAS_DIGITS` digits."""
    return (
        is_number_token(value)
        and _LETTER.search(value) is not None
        and len(_DIGIT.findall(value)) >= MIN_ALIAS_DIGITS
    )


def is_storable(link: Link) -> bool:
    """Whether `link` satisfies the table's shape CHECKs (method, tier, evidence)."""
    return (
        _METHOD.fullmatch(link.method) is not None
        and 1 <= link.tier <= MAX_TIER
        and _EVIDENCE.fullmatch(link.evidence) is not None
    )


def project_tokens(projects: Iterable[ProjectKeys]) -> tuple[dict[str, str], int]:
    """Lower-cased number token -> Project, and how many tokens two Projects claimed.

    A Project's number counts when `is_number_token`; an alias only when
    `is_alias_token`. A token claimed by more than one Project is dropped (ambiguous).
    """
    claims: dict[str, set[str]] = defaultdict(set)
    for project in projects:
        number = (project.project_number or "").strip()
        if number and is_number_token(number):
            claims[number.lower()].add(project.project_id)
        for raw in project.aliases:
            alias = raw.strip()
            if alias and is_alias_token(alias):
                claims[alias.lower()].add(project.project_id)
    tokens = {token: next(iter(owners)) for token, owners in claims.items() if len(owners) == 1}
    return tokens, sum(1 for owners in claims.values() if len(owners) > 1)


def token_pattern(tokens: Iterable[str]) -> str:
    """One regular expression that finds any of `tokens` as a whole token, captured.

    For PostgreSQL's `regexp_matches(..., 'gi')` and Python's `re.finditer(..., re.I)`
    alike: bracket classes, escaped `.`, lookarounds and one capture group (the
    alternation is longest first). Every token must pass `is_number_token`.
    """
    ordered = sorted(set(tokens), key=lambda token: (-len(token), token))
    if not ordered or not all(is_number_token(token) for token in ordered):
        raise ValueError("not a number token")
    alternation = "|".join(token.replace(".", r"\.") for token in ordered)
    return f"{_EDGE_BEFORE}({alternation}){_EDGE_AFTER}"


def evidence_for_token(token: str) -> str:
    """The evidence descriptor of a number token: a SHA-256 prefix, never the token."""
    return "tok:" + hashlib.sha256(token.lower().encode()).hexdigest()[:16]


def _direct(hits: Iterable[Hit]) -> dict[tuple[str, str, LinkMethod], str]:
    """One evidence per (message, project, method): the smallest, so a pass is stable."""
    found: dict[tuple[str, str, LinkMethod], str] = {}
    for hit in hits:
        key = (hit.message_id, hit.project_id, hit.method)
        held = found.get(key)
        if held is None or hit.evidence < held:
            found[key] = hit.evidence
    return found


def derive(
    messages: Sequence[MessageFact],
    hits: Iterable[Hit],
    scope: Collection[str] | None = None,
) -> Derivation:
    """Every link of the `scope` messages from the rules' `hits`, plus propagation.

    `messages` holds the scope (default: all of them) and every other message of
    their conversations, which serve as context for propagation only. Hits on a
    message outside `messages` are ignored. A message with no direct link inherits
    a conversation link only from the other messages' tier 1-2 links (number and
    title rules; a participant link never stamps a thread), and only when those
    name exactly one Project. Counts, over the scope: `messages`,
    `messages_linked`, `links`, per-method `method_<m>`, `ambiguous` (messages whose
    strongest tier names several Projects), `conflicted` (unlinked messages of a
    conversation whose tier 1-2 links disagree) and `unlinked`.
    """
    known = {message.message_id for message in messages}
    inside = known if scope is None else known & set(scope)
    direct = {key: value for key, value in _direct(hits).items() if key[0] in known}
    if any(method is LinkMethod.CONVERSATION for _, _, method in direct):
        raise ValueError("conversation links are derived here, never supplied")
    by_message: dict[str, set[str]] = defaultdict(set)
    strong: dict[str, set[str]] = defaultdict(set)
    for message_id, project_id, method in direct:
        by_message[message_id].add(project_id)
        if METHOD_TIERS[method] <= PROPAGATING_MAX_TIER:
            strong[message_id].add(project_id)
    by_conversation: dict[str, list[MessageFact]] = defaultdict(list)
    for message in messages:
        if message.conversation_id is not None:
            by_conversation[message.conversation_id].append(message)
    links = [
        Link(message_id, project_id, method.value, METHOD_TIERS[method], evidence)
        for (message_id, project_id, method), evidence in direct.items()
        if message_id in inside
    ]
    conflicted = 0
    for members in by_conversation.values():
        linked = sorted(m.message_id for m in members if m.message_id in strong)
        orphans = [
            m.message_id
            for m in members
            if m.message_id not in by_message and m.message_id in inside
        ]
        if not linked or not orphans:
            continue
        projects = set().union(*(strong[message_id] for message_id in linked))
        if len(projects) != 1:
            conflicted += len(orphans)
            continue
        (project_id,) = projects
        source = linked[0]
        for message_id in orphans:
            links.append(
                Link(
                    message_id,
                    project_id,
                    LinkMethod.CONVERSATION.value,
                    METHOD_TIERS[LinkMethod.CONVERSATION],
                    f"msg:{source}",
                )
            )
    links.sort(key=lambda link: (link.message_id, link.project_id, link.method))
    grouped: dict[str, list[Link]] = defaultdict(list)
    for link in links:
        grouped[link.message_id].append(link)
    ambiguous = sum(
        1
        for own in grouped.values()
        if chunk_project(own) is None and _top_projects(own) is not None
    )
    methods = Counter(link.method for link in links)
    counts: dict[str, int] = {
        "messages": len(inside),
        "messages_linked": len(grouped),
        "links": len(links),
        "ambiguous": ambiguous,
        "conflicted": conflicted,
        "unlinked": len(inside) - len(grouped),
    }
    counts.update({f"method_{method.value}": methods[method.value] for method in LinkMethod})
    return Derivation(links=tuple(links), counts=counts)


def decides(link: Link) -> bool:
    """Whether `link` may decide a Project: deterministic and not a participant hint."""
    return link.tier <= DETERMINISTIC_MAX_TIER and link.tier != PARTICIPANT_TIER


def _top_projects(links: Iterable[Link]) -> frozenset[str] | None:
    """The Projects at the strongest deciding tier present, or `None` without one.

    Every Project linked at that tier stays (a message number-linked to two Projects
    is a two-Project message). Participant links never count.
    """
    own = [link for link in links if decides(link)]
    if not own:
        return None
    best = min(link.tier for link in own)
    return frozenset(link.project_id for link in own if link.tier == best)


def chunk_project(links: Iterable[Link]) -> str | None:
    """A message's chunk Project: the one Project of its strongest deciding tier.

    `None` when it has no deciding link or that tier names several Projects
    (ambiguous never guesses). A participant hint or a suggested tier never decides
    it. The store's SQL (`embedding_chunks.message_chunk_project`) is the same rule,
    pinned to this one by a database test.
    """
    top = _top_projects(links)
    if top is None or len(top) != 1:
        return None
    (project_id,) = top
    return project_id


def filter_projects(links: Iterable[Link]) -> frozenset[str]:
    """The Projects the Project filter finds a message under (module docstring).

    Every Project of its strongest deciding tier; none for a message whose only
    deterministic links are participant hints. The store's SQL
    (`embedding_chunks._mail_linked_to`) is the same rule, pinned to this one by a
    database test.
    """
    return _top_projects(links) or frozenset()

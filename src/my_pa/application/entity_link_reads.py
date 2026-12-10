"""`knowledge.entity_links.read` (WP-ELR-2a): one entity's derived source links, metadata only.

The derived link table (`source_entity_links`, WP-ELR-1) holds which entities each
indexed source names, in which role and by which exact rule. This read answers it
for one entity the Principal owns:

* `entity`: its id, display name, type and status from the entity directory; an
  entity the Principal does not own is `not_found` (indistinguishable from one
  that does not exist);
* `counts`: the links the read pages through (after the kind admission and the
  `source_kind` and `roles` filters), in total, by role and by source kind. A
  point-in-time count: it is taken in its own statement, so while the link pass
  writes, `total` can differ from the rows a walk of every page returns;
* `links`: one page of link rows (`source_kind`, `source_id`, `role`, `method`, the
  source's newest indexed `item_time`), newest source first, a source with no
  time after every dated one, then by kind, source id and role. A row carries a
  `label` (a message's subject or a Meeting's title, at most `LABEL_CHARS`
  characters) only when its kind is one of `LABEL_SOURCES`; otherwise the key is
  absent. Never body text;
* `excluded_kinds`: each linked kind the read left out, with its reason, in the
  semantic search's words (`not_served`, `not_granted`).

**Admission.** A link discloses that a source of its kind names the entity, so a
kind is read only when the caller may read that kind's sources: the service
passes the kinds `semantic_search.admit_kinds` admits (the build serves the
kind's read capability and, for a remote caller, its grant set holds it). Rows,
counts and labels all come from the admitted kinds alone; the others appear only
in `excluded_kinds`. For a remote caller a link to a Knowledge Assertion that is
`withheld_remote` (R6 section 5.2) is left out of rows and counts alike, as the
semantic search leaves out its chunks.

**Roles.** `roles` defaults to `DEFAULT_CONSUMER_ROLES`, every role but `mention`:
participant links were verified accurate, while about half the mention links sit
in distribution lists and digests. A mention is read only when `roles` names it.

**Paging.** `next_cursor` is the unpadded base64url of canonical JSON
`{"v": 1, "b": <binding>, "p": [<item time or null>, <kind>, <source id>, <role>]}`,
the last row's key in the order above (keyset, so a page is stable while links
change elsewhere). It carries no authority: `b` is a digest of the Principal, the
entity, the kind filter and the roles, so a token from another Principal or
another filter is `invalid_request` / `cursor`, as is a malformed one.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final

from my_pa.application.errors import InvalidRequestError, NotFoundError, SafeDetail
from my_pa.contracts.ports import EntityLinkReadRepository
from my_pa.domain.common.identifiers import IdKind, InvalidIdentifierError, validate_identifier
from my_pa.domain.search.entity_links import (
    DEFAULT_CONSUMER_ROLES,
    LINKED_KINDS,
    EntityLinkRow,
    LinkPosition,
    LinkRole,
)
from my_pa.domain.search.semantic_sources import SemanticSourceKind

__all__ = [
    "CURSOR_VERSION",
    "DEFAULT_LIMIT",
    "LABEL_CHARS",
    "LABEL_SOURCES",
    "MAX_CURSOR_CHARACTERS",
    "MAX_LIMIT",
    "EntityLinksReadRequest",
    "decode_cursor",
    "encode_cursor",
    "link_roles_of",
    "read_entity_links",
    "requested_kinds",
]

#: The most link rows one page carries, and the default.
MAX_LIMIT: Final = 100
DEFAULT_LIMIT: Final = 25
#: The longest label, in characters (an ellipsis included).
LABEL_CHARS: Final = 120
#: The kinds whose source has a cheap human label: mail (its subject) and the
#: Meeting-keyed kinds (the Meeting's title).
LABEL_SOURCES: Final = (
    SemanticSourceKind.COMMUNICATION_MESSAGE,
    SemanticSourceKind.MEETING,
    SemanticSourceKind.MEETING_NOTE,
    SemanticSourceKind.MEETING_PREP,
    SemanticSourceKind.MEETING_TRANSCRIPT,
)
#: The `v` of every cursor this module writes, and the longest token it reads.
CURSOR_VERSION: Final = 1
MAX_CURSOR_CHARACTERS: Final = 1024

_KEYS: Final = frozenset({"v", "b", "p"})


def link_roles_of(roles: object, detail: SafeDetail) -> tuple[LinkRole, ...]:
    """The roles a consumer reads, in enum order: `DEFAULT_CONSUMER_ROLES` when `None`,
    else the named ones (non-empty, each a `LinkRole` value, no repeats), or
    `invalid_request` naming `detail`."""
    if roles is None:
        return DEFAULT_CONSUMER_ROLES
    allowed = {role.value: role for role in LinkRole}
    if (
        not isinstance(roles, (list, tuple))
        or not roles
        or any(not isinstance(role, str) or role not in allowed for role in roles)
        or len(set(roles)) != len(roles)
    ):
        raise InvalidRequestError(detail, allowed_values={detail: tuple(allowed)})
    named = frozenset(str(role) for role in roles)
    return tuple(role for role in LinkRole if role.value in named)


def _binding(
    principal_id: str,
    entity_id: str,
    source_kind: SemanticSourceKind | None,
    roles: Sequence[LinkRole],
) -> str:
    material = "\x1f".join(
        (
            "knowledge.entity_links.read",
            principal_id,
            entity_id,
            source_kind.value if source_kind is not None else "",
            ",".join(role.value for role in roles),
        )
    )
    return hashlib.sha256(material.encode()).hexdigest()


def _instant(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def encode_cursor(binding: str, position: LinkPosition) -> str:
    """The opaque token naming `position` under `binding` (module docstring)."""
    item_time = _instant(position.item_time) if position.item_time is not None else None
    body = json.dumps(
        {
            "v": CURSOR_VERSION,
            "b": binding,
            "p": [item_time, position.source_kind, position.source_id, position.role],
        },
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    )
    return base64.urlsafe_b64encode(body.encode("ascii")).decode("ascii").rstrip("=")


def _malformed() -> InvalidRequestError:
    return InvalidRequestError(SafeDetail.CURSOR)


def decode_cursor(token: object, binding: str) -> LinkPosition:
    """The position `token` names, or `invalid_request` / `cursor` when it is
    malformed or was issued for another Principal, entity or filter."""
    if not isinstance(token, str) or not 1 <= len(token) <= MAX_CURSOR_CHARACTERS:
        raise _malformed()
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        body = json.loads(raw.decode("ascii"))
    except (binascii.Error, ValueError, UnicodeDecodeError):
        raise _malformed() from None
    if (
        not isinstance(body, dict)
        or set(body) != _KEYS
        or type(body["v"]) is not int
        or body["v"] != CURSOR_VERSION
    ):
        raise _malformed()
    if body["b"] != binding:
        raise _malformed()
    position = body["p"]
    if (
        not isinstance(position, list)
        or len(position) != 4
        or not all(isinstance(part, str) for part in position[1:])
        or (position[0] is not None and not isinstance(position[0], str))
    ):
        raise _malformed()
    item_time: datetime | None = None
    if position[0] is not None:
        try:
            item_time = datetime.strptime(position[0], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
        except ValueError:
            raise _malformed() from None
    return LinkPosition(item_time, position[1], position[2], position[3])


@dataclass(frozen=True, slots=True)
class EntityLinksReadRequest:
    """A validated `knowledge.entity_links.read` request (cursor still opaque)."""

    entity_id: str
    source_kind: SemanticSourceKind | None
    roles: tuple[LinkRole, ...]
    limit: int
    cursor: str | None

    @classmethod
    def build(
        cls,
        *,
        entity_id: object,
        source_kind: object,
        roles: object,
        limit: object,
        cursor: object,
    ) -> EntityLinksReadRequest:
        """The request, or `invalid_request` naming the first bad field."""
        if not isinstance(entity_id, str):
            raise InvalidRequestError(SafeDetail.ENTITY_ID)
        try:
            validate_identifier(entity_id, IdKind.ENTITY)
        except InvalidIdentifierError:
            raise InvalidRequestError(SafeDetail.ENTITY_ID) from None
        kind: SemanticSourceKind | None = None
        if source_kind is not None:
            allowed = {linked.value: linked for linked in LINKED_KINDS}
            if not isinstance(source_kind, str) or source_kind not in allowed:
                raise InvalidRequestError(
                    SafeDetail.SOURCE_KIND,
                    allowed_values={SafeDetail.SOURCE_KIND: tuple(allowed)},
                )
            kind = allowed[source_kind]
        resolved = link_roles_of(roles, SafeDetail.ROLES)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
            raise InvalidRequestError(SafeDetail.LIMIT)
        if cursor is not None and (
            not isinstance(cursor, str) or not 1 <= len(cursor) <= MAX_CURSOR_CHARACTERS
        ):
            raise InvalidRequestError(SafeDetail.CURSOR)
        return cls(
            entity_id=entity_id,
            source_kind=kind,
            roles=resolved,
            limit=limit,
            cursor=cursor if isinstance(cursor, str) else None,
        )


def _row_payload(row: EntityLinkRow) -> dict[str, object]:
    payload: dict[str, object] = {
        "source_kind": row.source_kind,
        "source_id": row.source_id,
        "role": row.role,
        "method": row.method,
        "item_time": row.item_time.isoformat() if row.item_time is not None else None,
    }
    if row.label is not None:
        payload["label"] = row.label
    return payload


def _counted(pairs: Sequence[tuple[str, str, int]]) -> Mapping[str, object]:
    by_role: dict[str, int] = {}
    by_kind: dict[str, int] = {}
    for kind, role, links in pairs:
        by_role[role] = by_role.get(role, 0) + links
        by_kind[kind] = by_kind.get(kind, 0) + links
    return {
        "total": sum(by_role.values()),
        "by_role": {role.value: by_role[role.value] for role in LinkRole if role.value in by_role},
        "by_source_kind": {
            kind.value: by_kind[kind.value] for kind in SemanticSourceKind if kind.value in by_kind
        },
    }


def requested_kinds(request: EntityLinksReadRequest) -> tuple[SemanticSourceKind, ...]:
    """The kinds the request reads before admission: its `source_kind`, else every
    linked kind."""
    return (request.source_kind,) if request.source_kind is not None else LINKED_KINDS


def read_entity_links(
    repository: EntityLinkReadRepository,
    principal_id: str,
    request: EntityLinksReadRequest,
    *,
    admitted: Sequence[SemanticSourceKind],
    excluded: Sequence[tuple[SemanticSourceKind, str]],
    remote: bool,
) -> dict[str, object]:
    """The answer (module docstring). `admitted` are the kinds the caller may read
    (rows, counts and labels come from these alone), `excluded` the others with
    their reasons; `remote` withholds `withheld_remote` Knowledge Assertions.
    Raises `NotFoundError` for an entity it does not own."""
    binding = _binding(principal_id, request.entity_id, request.source_kind, request.roles)
    after = decode_cursor(request.cursor, binding) if request.cursor is not None else None
    subject = repository.subject(principal_id, request.entity_id)
    if subject is None:
        raise NotFoundError(SafeDetail.ENTITY_ID)
    kind = request.source_kind.value if request.source_kind is not None else None
    roles = tuple(role.value for role in request.roles)
    wanted = frozenset(requested_kinds(request))
    kinds = tuple(admitted_kind.value for admitted_kind in admitted if admitted_kind in wanted)
    counts = repository.link_counts(
        principal_id, request.entity_id, kinds=kinds, roles=roles, withhold_remote=remote
    )
    # One more than the page, to know whether another follows.
    rows = repository.link_page(
        principal_id,
        request.entity_id,
        kinds=kinds,
        roles=roles,
        withhold_remote=remote,
        after=after,
        limit=request.limit + 1,
        label_kinds=frozenset(source.value for source in LABEL_SOURCES) & frozenset(kinds),
        label_chars=LABEL_CHARS,
    )
    page = rows[: request.limit]
    more = len(rows) > request.limit
    return {
        "entity": {
            "entity_id": subject.entity_id,
            "display_name": subject.display_name,
            "entity_type": subject.entity_type,
            "status": subject.status,
        },
        "filter": {"source_kind": kind, "roles": list(roles)},
        "counts": _counted(counts),
        "links": [_row_payload(row) for row in page],
        "excluded_kinds": [
            {"source_kind": excluded_kind.value, "reason": reason}
            for excluded_kind, reason in excluded
        ],
        "next_cursor": encode_cursor(binding, page[-1].position) if more and page else None,
    }

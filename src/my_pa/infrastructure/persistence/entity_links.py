"""Persistence for WP-ELR-1 source entity links: the directory, the mentions, the links.

One `Connection` (one transaction) per store. Every statement is partitioned
through `principal_scope`: reads through `principal_scoped`, joins and correlated
subqueries through `matching_partition_criterion` or `partition_criterion`,
deletes through `partition_criterion`, inserts through `principal_bound_values`.
It reads the index (`embedding_chunks`), the entity directory (`entities`,
`entity_names`, `entity_aliases`, `entity_communication_methods`) and the
sources' mentions (`communication_participants`, `meeting_attendees`,
`meeting_transcripts`, `meeting_note_versions`, `standup_items`), and writes only
`source_entity_links` and `source_entity_link_states`. It never writes an entity,
an attendee or any identity table.

**The loader registry** (`LOADERS`). One function per linked kind reads one
source's `SourceInput` (its text and/or structured records) for the kind's
resolver in `domain.search.entity_links.RESOLVERS`; the two registries name the
same kinds (checked at import). Adding a kind is one loader here and one resolver
there; the tables, the step and the CLI do not change.

**Which sources are stale** (`stale_sources`). The indexed sources of the linked
kinds (one row per `(source_kind, source_id)` in `embedding_chunks`), each with its
*link version*: the index's source version, plus, for a kind registered in
`FINGERPRINTS`, a fingerprint of input the index version does not cover (mail: the
number of participant rows, which are only ever added; a meeting: an MD5 of its
attendee rows). A source is stale when it has no state row, or its state's link
version or the digest of its kind's directory scope differs. Never-linked sources
first, then moved link versions, then digest-only refreshes, newest first within
each (`item_time`), bounded by `limit`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from types import MappingProxyType
from typing import Any, Final, cast

from sqlalchemy import (
    Table,
    Text,
    and_,
    case,
    delete,
    func,
    insert,
    literal,
    literal_column,
    select,
    tuple_,
)
from sqlalchemy import cast as sql_cast
from sqlalchemy.dialects.postgresql import aggregate_order_by as _aggregate_order_by
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection
from sqlalchemy.sql import ColumnElement, Select

from my_pa.domain.search.entity_links import (
    LINKED_KINDS,
    RESOLVERS,
    DirectoryEntry,
    KeyKind,
    KindCoverage,
    Link,
    LinkMethod,
    LinkRole,
    Record,
    SourceInput,
    StaleSource,
)
from my_pa.domain.search.semantic_sources import SemanticSourceKind
from my_pa.infrastructure.persistence.principal_scope import (
    PrincipalContext,
    capture_context,
    matching_partition_criterion,
    partition_criterion,
    principal_bound_values,
    principal_scoped,
)
from my_pa.infrastructure.persistence.tables import (
    communication_participants,
    embedding_chunks,
    entities,
    entity_aliases,
    entity_communication_methods,
    entity_names,
    meeting_attendees,
    meeting_note_versions,
    meeting_transcripts,
    source_entity_link_states,
    source_entity_links,
    standup_items,
    standup_list_snapshots,
)

__all__ = ["FINGERPRINTS", "LOADERS", "Loader", "SqlEntityLinkStore"]

links_table = source_entity_links
states = source_entity_link_states
chunks = embedding_chunks

#: `aggregate_order_by`, typed: untyped at the declared SQLAlchemy floor (see
#: `persistence.embedding_chunks`).
aggregate_order_by = cast("Callable[..., ColumnElement[Any]]", _aggregate_order_by)

_KIND_VALUES: Final = tuple(kind.value for kind in LINKED_KINDS)
_ACTIVE: Final = "active"
_DIRECTORY_TYPES: Final = ("person", "organization")
_EMAIL: Final = "email"
#: Rows per `IN (...)` when deleting by key.
_BATCH: Final = 500


def _indexed(context: PrincipalContext) -> Select[Any]:
    """One row per indexed source of a linked kind: its version and newest item time."""
    return (
        principal_scoped(
            select(
                chunks.c.source_kind,
                chunks.c.source_id,
                func.max(chunks.c.source_version).label("source_version"),
                func.max(chunks.c.item_time).label("item_time"),
            ),
            chunks,
            context,
        )
        .where(chunks.c.source_kind.in_(_KIND_VALUES))
        .group_by(chunks.c.source_kind, chunks.c.source_id)
    )


def _participant_counts(context: PrincipalContext) -> Select[Any]:
    """A message's participant row count, as its fingerprint.

    Sound only because `communication_participants` is insert-only: ingestion adds
    a participant observed later (`insert_participants`, `ON CONFLICT DO NOTHING`)
    and nothing updates or deletes one, so any change to a message's participants
    moves the count. `tests/architecture/test_communication_participants_are_insert_only.py`
    pins that; a writer that updates or deletes them must replace this count with a
    digest of the rows.
    """
    p = communication_participants
    return principal_scoped(
        select(
            p.c.message_id.label("source_id"),
            func.concat(":p", sql_cast(func.count(), Text)).label("fingerprint"),
        ),
        p,
        context,
    ).group_by(p.c.message_id)


def _attendee_digests(context: PrincipalContext) -> Select[Any]:
    a = meeting_attendees
    row = func.concat_ws(
        "|",
        a.c.attendee_id,
        func.coalesce(a.c.email_normalized, ""),
        sql_cast(a.c.is_organizer, Text),
        sql_cast(a.c.removed_at.is_(None), Text),
    )
    return principal_scoped(
        select(
            a.c.meeting_id.label("source_id"),
            func.concat(
                ":a",
                func.md5(
                    func.string_agg(row, aggregate_order_by(literal_column("','"), a.c.attendee_id))
                ),
            ).label("fingerprint"),
        ),
        a,
        context,
    ).group_by(a.c.meeting_id)


def _current_standup_items(context: PrincipalContext, *columns: ColumnElement[Any]) -> Select[Any]:
    """`columns` of the items of each list's current snapshot (the index's rule: the
    newest snapshot with at least one item), keyed as the index keys them."""
    snaps, rows = standup_list_snapshots, standup_items
    newer = cast(Table, snaps.alias("newer_standup_snapshots"))
    superseded = (
        select(literal(1))
        .where(
            matching_partition_criterion(newer, snaps),
            newer.c.list_name == snaps.c.list_name,
            newer.c.row_count > 0,
            tuple_(newer.c.as_of_date, newer.c.exported_at, newer.c.snapshot_id)
            > tuple_(snaps.c.as_of_date, snaps.c.exported_at, snaps.c.snapshot_id),
        )
        .exists()
    )
    joined = rows.join(
        snaps,
        and_(
            matching_partition_criterion(snaps, rows),
            snaps.c.snapshot_id == rows.c.snapshot_id,
        ),
    )
    return principal_scoped(select(*columns).select_from(joined), rows, context).where(~superseded)


def _standup_members(context: PrincipalContext) -> Select[Any]:
    """An item's team member, as its fingerprint: the index versions an item by its
    text and `Modified`, so a reassignment with an unchanged `Modified` would not move it."""
    rows, snaps = standup_items, standup_list_snapshots
    return _current_standup_items(
        context,
        func.concat(snaps.c.list_name, ":", rows.c.item_key).label("source_id"),
        func.concat(":m", func.md5(func.coalesce(rows.c.team_member, ""))).label("fingerprint"),
    )


#: Kind -> its fingerprint statement (`source_id`, `fingerprint`), for input the
#: index's source version does not cover. A kind absent here is versioned by the
#: index alone.
FINGERPRINTS: Final[Mapping[SemanticSourceKind, Callable[[PrincipalContext], Select[Any]]]] = (
    MappingProxyType(
        {
            SemanticSourceKind.COMMUNICATION_MESSAGE: _participant_counts,
            SemanticSourceKind.MEETING: _attendee_digests,
            SemanticSourceKind.STANDUP_ITEM: _standup_members,
        }
    )
)

#: One kind's loader: one source's input, read in the caller's transaction.
type Loader = Callable[[Connection, PrincipalContext, StaleSource], SourceInput]


def _input(
    context: PrincipalContext,
    source: StaleSource,
    *,
    text: str | None = None,
    records: tuple[Record, ...] = (),
) -> SourceInput:
    return SourceInput(
        principal_id=context.capture_principal_id or "",
        kind=source.kind,
        source_id=source.source_id,
        link_version=source.link_version,
        text=text,
        records=records,
    )


def _load_mail(
    connection: Connection, context: PrincipalContext, source: StaleSource
) -> SourceInput:
    p = communication_participants
    rows = connection.execute(
        principal_scoped(select(p.c.field, p.c.address), p, context).where(
            p.c.message_id == source.source_id
        )
    )
    return _input(
        context, source, records=tuple({"field": r.field, "address": r.address} for r in rows)
    )


def _load_meeting(
    connection: Connection, context: PrincipalContext, source: StaleSource
) -> SourceInput:
    a = meeting_attendees
    rows = connection.execute(
        principal_scoped(
            select(a.c.email_normalized, a.c.is_organizer, a.c.removed_at), a, context
        ).where(a.c.meeting_id == source.source_id)
    )
    return _input(
        context,
        source,
        records=tuple(
            {
                "email": r.email_normalized,
                "organizer": bool(r.is_organizer),
                "removed": r.removed_at is not None,
            }
            for r in rows
        ),
    )


def _load_transcript(
    connection: Connection, context: PrincipalContext, source: StaleSource
) -> SourceInput:
    t = meeting_transcripts
    text = connection.execute(
        principal_scoped(select(t.c.content_text), t, context).where(
            t.c.transcript_id == source.source_id
        )
    ).scalar_one_or_none()
    return _input(context, source, text=text)


def _load_note(
    connection: Connection, context: PrincipalContext, source: StaleSource
) -> SourceInput:
    n = meeting_note_versions
    text = connection.execute(
        principal_scoped(select(n.c.content_markdown), n, context)
        .where(n.c.meeting_id == source.source_id)
        .order_by(n.c.version_number.desc())
        .limit(1)
    ).scalar_one_or_none()
    return _input(context, source, text=text)


def _load_standup_item(
    connection: Connection, context: PrincipalContext, source: StaleSource
) -> SourceInput:
    """The team member of `<list_name>:<item_key>` in its list's current snapshot."""
    list_name, separator, item_key = source.source_id.partition(":")
    if not separator:
        return _input(context, source)
    rows, snaps = standup_items, standup_list_snapshots
    member = connection.execute(
        _current_standup_items(context, rows.c.team_member).where(
            snaps.c.list_name == list_name, rows.c.item_key == item_key
        )
    ).scalar_one_or_none()
    return _input(context, source, records=({"member": member},) if member else ())


#: The loader registry: one per linked kind (module docstring).
LOADERS: Final[Mapping[SemanticSourceKind, Loader]] = MappingProxyType(
    {
        SemanticSourceKind.COMMUNICATION_MESSAGE: _load_mail,
        SemanticSourceKind.MEETING: _load_meeting,
        SemanticSourceKind.MEETING_TRANSCRIPT: _load_transcript,
        SemanticSourceKind.MEETING_NOTE: _load_note,
        SemanticSourceKind.STANDUP_ITEM: _load_standup_item,
    }
)
if set(LOADERS) != set(RESOLVERS):  # pragma: no cover - an import-time wiring check
    raise RuntimeError("every linked kind has exactly one loader and one resolver")


class SqlEntityLinkStore:
    """The link tables and what they are derived from, over one connection."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    # --- the directory --------------------------------------------------------------

    def directory(self, principal_id: str) -> list[DirectoryEntry]:
        """Every key of every active person or organization (the rules filter again)."""
        context = capture_context(principal_id)
        owner = entities
        found: list[DirectoryEntry] = []
        rows = self._connection.execute(
            principal_scoped(
                select(
                    owner.c.entity_id,
                    owner.c.entity_type,
                    owner.c.status,
                    owner.c.display_name,
                    owner.c.canonical_name,
                ),
                owner,
                context,
            ).where(owner.c.entity_type.in_(_DIRECTORY_TYPES), owner.c.status == _ACTIVE)
        )
        for row in rows:
            for value in {row.display_name, row.canonical_name}:
                found.append(
                    DirectoryEntry(row.entity_id, row.entity_type, row.status, KeyKind.NAME, value)
                )
        for table, value_column, kind in (
            (entity_names, "display_value", KeyKind.NAME),
            (entity_aliases, "display_value", KeyKind.ALIAS),
            (entity_communication_methods, "normalized_value", KeyKind.EMAIL),
        ):
            joined = table.join(
                owner,
                and_(
                    matching_partition_criterion(owner, table),
                    owner.c.entity_id == table.c.entity_id,
                ),
            )
            statement = principal_scoped(
                select(
                    owner.c.entity_id,
                    owner.c.entity_type,
                    owner.c.status,
                    table.c[value_column].label("value"),
                    table.c.state,
                    table.c.effective_from,
                    table.c.effective_to,
                ).select_from(joined),
                table,
                context,
            ).where(
                owner.c.entity_type.in_(_DIRECTORY_TYPES),
                owner.c.status == _ACTIVE,
                table.c.state == _ACTIVE,
            )
            if kind is KeyKind.EMAIL:
                statement = statement.where(table.c.method_type_code == _EMAIL)
            for row in self._connection.execute(statement):
                found.append(
                    DirectoryEntry(
                        row.entity_id,
                        row.entity_type,
                        row.status,
                        kind,
                        row.value,
                        row.state,
                        row.effective_from,
                        row.effective_to,
                    )
                )
        return found

    # --- which sources to resolve ---------------------------------------------------

    def stale_sources(
        self, principal_id: str, digests: Mapping[SemanticSourceKind, str], limit: int
    ) -> list[StaleSource]:
        """Indexed sources with no state, or a moved link version, or a moved digest of
        the directory scope their kind reads (`digests`, per kind).

        Ordered so a backlog of refreshes never delays a first link: never-linked
        sources first, then those whose link version moved, then digest-only
        refreshes; newest first within each.
        """
        context = capture_context(principal_id)
        indexed = _indexed(context).subquery("indexed")
        joined: Any = indexed
        branches: list[tuple[ColumnElement[bool], ColumnElement[Any]]] = []
        for kind, statement in FINGERPRINTS.items():
            prints = statement(context).subquery(f"fingerprint_{kind.value}")
            joined = joined.outerjoin(
                prints,
                and_(
                    indexed.c.source_kind == kind.value, prints.c.source_id == indexed.c.source_id
                ),
            )
            branches.append(
                (
                    indexed.c.source_kind == kind.value,
                    func.concat(indexed.c.source_version, func.coalesce(prints.c.fingerprint, "")),
                )
            )
        version = (
            case(*branches, else_=indexed.c.source_version)
            if branches
            else (indexed.c.source_version)
        )
        joined = joined.outerjoin(
            states,
            and_(
                partition_criterion(states, context),
                states.c.source_kind == indexed.c.source_kind,
                states.c.source_id == indexed.c.source_id,
            ),
        )
        digest = case(
            *((indexed.c.source_kind == kind.value, value) for kind, value in digests.items()),
            else_=literal(""),
        )
        priority = case(
            (states.c.source_id.is_(None), 0),
            (states.c.link_version != version, 1),
            else_=2,
        )
        inner = (
            select(
                indexed.c.source_kind,
                indexed.c.source_id,
                indexed.c.item_time,
                version.label("link_version"),
                priority.label("priority"),
            )
            .select_from(joined)
            .where(
                indexed.c.source_kind.in_([kind.value for kind in digests]),
                (states.c.source_id.is_(None))
                | (states.c.directory_digest != digest)
                | (states.c.link_version != version),
            )
        ).subquery("stale")
        rows = self._connection.execute(
            select(inner.c.source_kind, inner.c.source_id, inner.c.link_version)
            .order_by(
                inner.c.priority,
                inner.c.item_time.desc().nulls_last(),
                inner.c.source_kind,
                inner.c.source_id,
            )
            .limit(limit)
        )
        return [
            StaleSource(SemanticSourceKind(row.source_kind), row.source_id, row.link_version)
            for row in rows
        ]

    # --- one source's input -------------------------------------------------------

    def load(self, principal_id: str, source: StaleSource) -> SourceInput:
        """The source's input through its kind's registered loader."""
        loader = LOADERS.get(source.kind)
        if loader is None:
            raise ValueError(f"source kind {source.kind.value} carries no entity links")
        return loader(self._connection, capture_context(principal_id), source)

    # --- writing one source's links -------------------------------------------------

    def replace(
        self,
        principal_id: str,
        source: StaleSource,
        digest: str,
        wanted: Sequence[Link],
        now: datetime,
    ) -> tuple[int, int]:
        """Make the source's links exactly `wanted` and record its state.

        Answers `(written, removed)`: rows inserted and rows deleted. An unchanged
        link is left in place (its `created_at` is when it was first made).
        """
        context = capture_context(principal_id)
        mine = and_(
            partition_criterion(links_table, context),
            links_table.c.source_kind == source.kind.value,
            links_table.c.source_id == source.source_id,
        )
        held = {
            (row.entity_id, LinkRole(row.role)): LinkMethod(row.method)
            for row in self._connection.execute(
                select(links_table.c.entity_id, links_table.c.role, links_table.c.method).where(
                    mine
                )
            )
        }
        target = {(link.entity_id, link.role): link.method for link in wanted}
        stale = [key for key, method in held.items() if target.get(key) is not method]
        fresh = [key for key, method in target.items() if held.get(key) is not method]
        removed = 0
        for start in range(0, len(stale), _BATCH):
            batch = [(entity_id, role.value) for entity_id, role in stale[start : start + _BATCH]]
            removed += self._connection.execute(
                delete(links_table).where(
                    mine, tuple_(links_table.c.entity_id, links_table.c.role).in_(batch)
                )
            ).rowcount
        if fresh:
            self._connection.execute(
                insert(links_table),
                [
                    principal_bound_values(
                        {
                            "source_kind": source.kind.value,
                            "source_id": source.source_id,
                            "entity_id": entity_id,
                            "role": role.value,
                            "method": target[(entity_id, role)].value,
                            "created_at": now,
                        },
                        links_table,
                        context,
                    )
                    for entity_id, role in fresh
                ],
            )
        values = {
            "link_version": source.link_version,
            "directory_digest": digest,
            "link_count": len(target),
            "resolved_at": now,
        }
        self._connection.execute(
            pg_insert(states)
            .values(
                principal_bound_values(
                    {"source_kind": source.kind.value, "source_id": source.source_id, **values},
                    states,
                    context,
                )
            )
            .on_conflict_do_update(constraint="source_entity_link_states_pkey", set_=values)
        )
        return len(fresh), removed

    # --- the sweep ------------------------------------------------------------------

    def sweep(self, principal_id: str) -> int:
        """Delete the links and states of vanished sources and the links of entities no
        longer active. Answers the number of link rows deleted."""
        context = capture_context(principal_id)
        removed = 0
        for table in (links_table, states):
            still_indexed = (
                select(literal(1))
                .where(
                    matching_partition_criterion(chunks, table),
                    chunks.c.source_kind == table.c.source_kind,
                    chunks.c.source_id == table.c.source_id,
                )
                .exists()
            )
            count = self._connection.execute(
                delete(table).where(partition_criterion(table, context), ~still_indexed)
            ).rowcount
            if table is links_table:
                removed += count
        active = (
            select(literal(1))
            .where(
                matching_partition_criterion(entities, links_table),
                entities.c.entity_id == links_table.c.entity_id,
                entities.c.status == _ACTIVE,
            )
            .exists()
        )
        removed += self._connection.execute(
            delete(links_table).where(partition_criterion(links_table, context), ~active)
        ).rowcount
        return removed

    # --- coverage -------------------------------------------------------------------

    def coverage(self, principal_id: str) -> list[KindCoverage]:
        """Per linked kind: indexed sources, those with a link, distinct entities linked."""
        context = capture_context(principal_id)
        indexed = _indexed(context).subquery("indexed")
        totals: dict[str, int] = {
            row.source_kind: int(row.sources)
            for row in self._connection.execute(
                select(indexed.c.source_kind, func.count().label("sources")).group_by(
                    indexed.c.source_kind
                )
            )
        }
        in_index = (
            select(literal(1))
            .where(
                matching_partition_criterion(chunks, links_table),
                chunks.c.source_kind == links_table.c.source_kind,
                chunks.c.source_id == links_table.c.source_id,
            )
            .exists()
        )
        linked = {
            row.source_kind: (row.sources, row.entities)
            for row in self._connection.execute(
                principal_scoped(
                    select(
                        links_table.c.source_kind,
                        func.count(func.distinct(links_table.c.source_id)).label("sources"),
                        func.count(func.distinct(links_table.c.entity_id)).label("entities"),
                    ),
                    links_table,
                    context,
                )
                .where(in_index)
                .group_by(links_table.c.source_kind)
            )
        }
        return [
            KindCoverage(
                kind=kind,
                sources=int(totals.get(kind, 0)),
                linked_sources=int(linked.get(kind, (0, 0))[0]),
                entities=int(linked.get(kind, (0, 0))[1]),
            )
            for kind in _KIND_VALUES
        ]

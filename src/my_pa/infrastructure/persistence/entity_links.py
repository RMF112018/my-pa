"""Persistence for WP-ELR-1/1b source entity links: the directory, the mentions, the links.

One `Connection` (one transaction) per store. Every statement is partitioned
through `principal_scope`: reads through `principal_scoped`, joins and correlated
subqueries through `matching_partition_criterion` or `partition_criterion`,
deletes through `partition_criterion`, inserts through `principal_bound_values`.
It reads the index (`embedding_chunks`), the entity directory (`entities`,
`entity_names`, `entity_aliases`, `entity_communication_methods`) and the
sources' mentions (`communication_participants`, `meeting_attendees`,
`meeting_transcripts`, `meeting_note_versions`, `standup_items`,
`project_constraint_parties`) and, for the mention rule, the text the vector index
embeds (the index's own source readers, `SqlChunkRepository.load_sources`, cut by
`document_chunks`), and writes only
`source_entity_links` and `source_entity_link_states`. It never writes an entity,
an attendee or any identity table.

**The loader registry** (`LOADERS`). One function per linked kind with a rule
that reads records or raw text reads one source's `SourceInput` for the kind's
rules in `domain.search.entity_links.RESOLVERS`; a kind whose rules read only the
indexed text needs none (checked at import). `load_many` adds the indexed text
(`SourceInput.chunks`) of every `INDEX_TEXT_KINDS` source, one statement per kind
per batch, so a pass over thousands of sources does not issue one text query
each. Adding a kind is at most one loader here and one rule there; the tables, the
step and the CLI do not change.

**Which sources are stale** (`stale_sources`). The indexed sources of the linked
kinds (one row per `(source_kind, source_id)` in `embedding_chunks`), each with its
*link version*: the index's source version, plus, for a kind registered in
`FINGERPRINTS`, a fingerprint of input the index version does not cover (mail: the
number of participant rows, which are only ever added; a meeting: an MD5 of its
attendee rows; a constraint: an MD5 of its party rows). A source is stale when it
has no state row, or its state's link version or the digest of its kind's
directory scope differs. Never-linked sources
first, then moved link versions, then digest-only refreshes, newest first within
each (`item_time`), bounded by `limit`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace as _with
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
    or_,
    select,
    tuple_,
)
from sqlalchemy import cast as sql_cast
from sqlalchemy.dialects.postgresql import aggregate_order_by as _aggregate_order_by
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection
from sqlalchemy.sql import ColumnElement, Select

from my_pa.contracts.ports import EntityLinkReadRepository
from my_pa.domain.search.entity_links import (
    INDEX_TEXT_KINDS,
    LINKED_KINDS,
    RESOLVERS,
    DirectoryEntry,
    EntityLinkRow,
    EntityLinkSubject,
    KeyKind,
    KindCoverage,
    Link,
    LinkMethod,
    LinkPosition,
    LinkRole,
    Record,
    SourceInput,
    StaleSource,
)
from my_pa.domain.search.semantic_sources import SemanticSourceKind, document_chunks
from my_pa.infrastructure.persistence.embedding_chunks import SqlChunkRepository
from my_pa.infrastructure.persistence.knowledge_assertions import assertion_withheld_remote
from my_pa.infrastructure.persistence.principal_scope import (
    PrincipalContext,
    capture_context,
    matching_partition_criterion,
    partition_criterion,
    principal_bound_values,
    principal_scoped,
)
from my_pa.infrastructure.persistence.tables import (
    communication_messages,
    communication_participants,
    embedding_chunks,
    entities,
    entity_aliases,
    entity_communication_methods,
    entity_names,
    entity_person_organization_affiliations,
    knowledge_assertions,
    meeting_attendees,
    meeting_note_versions,
    meeting_transcripts,
    meetings,
    project_constraint_parties,
    source_entity_link_states,
    source_entity_links,
    standup_items,
    standup_list_snapshots,
)

__all__ = ["FINGERPRINTS", "LOADERS", "Loader", "SqlEntityLinkReads", "SqlEntityLinkStore"]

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
#: The stale listing's tiers, in the order a pass works them (`stale_sources`): no
#: state row, a moved link version, then only the scope digest moved (the last is
#: what `StaleSource.directory_changed` reports).
_NEVER_LINKED: Final = 0
_INPUT_MOVED: Final = 1
_DIGEST_ONLY: Final = 2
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


def _party_digests(context: PrincipalContext) -> Select[Any]:
    """A constraint's party rows, as its fingerprint: a party edit need not bump the
    constraint's own version."""
    q = project_constraint_parties
    row = func.concat_ws(
        "|",
        q.c.party_assignment_id,
        q.c.role,
        sql_cast(q.c.ordinal, Text),
        q.c.party_kind,
        func.coalesce(q.c.entity_id, ""),
        func.coalesce(q.c.display_label, ""),
        func.coalesce(q.c.original_label, ""),
    )
    return principal_scoped(
        select(
            q.c.constraint_id.label("source_id"),
            func.concat(
                ":q",
                func.md5(
                    func.string_agg(
                        row, aggregate_order_by(literal_column("','"), q.c.party_assignment_id)
                    )
                ),
            ).label("fingerprint"),
        ),
        q,
        context,
    ).group_by(q.c.constraint_id)


#: Kind -> its fingerprint statement (`source_id`, `fingerprint`), for input the
#: index's source version does not cover. A kind absent here is versioned by the
#: index alone.
FINGERPRINTS: Final[Mapping[SemanticSourceKind, Callable[[PrincipalContext], Select[Any]]]] = (
    MappingProxyType(
        {
            SemanticSourceKind.COMMUNICATION_MESSAGE: _participant_counts,
            SemanticSourceKind.MEETING: _attendee_digests,
            SemanticSourceKind.STANDUP_ITEM: _standup_members,
            SemanticSourceKind.CONSTRAINT: _party_digests,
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


def _load_constraint_parties(
    connection: Connection, context: PrincipalContext, source: StaleSource
) -> SourceInput:
    """The constraint's BIC and Responsible parties: role, kind, bound entity, label.

    Read only; `project_constraint_parties` is never written here.
    """
    q = project_constraint_parties
    rows = connection.execute(
        principal_scoped(
            select(q.c.role, q.c.party_kind, q.c.entity_id, q.c.display_label, q.c.original_label),
            q,
            context,
        )
        .where(q.c.constraint_id == source.source_id)
        .order_by(q.c.role, q.c.ordinal)
    )
    return _input(
        context,
        source,
        records=tuple(
            {
                "party_role": r.role,
                "party_kind": r.party_kind,
                "entity_id": r.entity_id,
                "label": r.display_label or r.original_label,
            }
            for r in rows
        ),
    )


#: The loader registry: one per linked kind with a rule that reads records or raw
#: text (module docstring).
LOADERS: Final[Mapping[SemanticSourceKind, Loader]] = MappingProxyType(
    {
        SemanticSourceKind.COMMUNICATION_MESSAGE: _load_mail,
        SemanticSourceKind.MEETING: _load_meeting,
        SemanticSourceKind.MEETING_TRANSCRIPT: _load_transcript,
        SemanticSourceKind.MEETING_NOTE: _load_note,
        SemanticSourceKind.STANDUP_ITEM: _load_standup_item,
        SemanticSourceKind.CONSTRAINT: _load_constraint_parties,
    }
)
if set(LOADERS) != {
    kind for kind, rules in RESOLVERS.items() if any(not rule.reads_index_text for rule in rules)
}:  # pragma: no cover - an import-time wiring check
    raise RuntimeError("every linked kind with a record rule has exactly one loader")
#: Rows of one batch's text statement.
_TEXT_BATCH: Final = 500


class SqlEntityLinkStore:
    """The link tables and what they are derived from, over one connection."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    # --- the directory --------------------------------------------------------------

    def crowded_organizations(self, principal_id: str, minimum: int) -> frozenset[str]:
        """The organizations with at least `minimum` distinct active affiliated persons.

        Their people link by email and exact name; the company's own name, said in
        passing, adds little (ELR-1c).
        """
        context = capture_context(principal_id)
        owner = entity_person_organization_affiliations
        rows = self._connection.execute(
            principal_scoped(
                select(owner.c.organization_entity_id)
                .where(owner.c.state == _ACTIVE, owner.c.organization_entity_id.is_not(None))
                .group_by(owner.c.organization_entity_id)
                .having(func.count(owner.c.person_entity_id.distinct()) >= minimum),
                owner,
                context,
            )
        )
        return frozenset(row.organization_entity_id for row in rows)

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
            found.append(
                DirectoryEntry(
                    row.entity_id,
                    row.entity_type,
                    row.status,
                    KeyKind.NAME,
                    row.display_name,
                    is_display_name=True,
                )
            )
            if row.canonical_name != row.display_name:
                # Stored normalized (case-folded, no diacritics): an exact-name key,
                # never a mention spelling (`DirectoryEntry.as_written`).
                found.append(
                    DirectoryEntry(
                        row.entity_id,
                        row.entity_type,
                        row.status,
                        KeyKind.NAME,
                        row.canonical_name,
                        as_written=False,
                    )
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
            (states.c.source_id.is_(None), _NEVER_LINKED),
            (states.c.link_version != version, _INPUT_MOVED),
            else_=_DIGEST_ONLY,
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
            select(inner.c.source_kind, inner.c.source_id, inner.c.link_version, inner.c.priority)
            .order_by(
                inner.c.priority,
                inner.c.item_time.desc().nulls_last(),
                inner.c.source_kind,
                inner.c.source_id,
            )
            .limit(limit)
        )
        return [
            StaleSource(
                SemanticSourceKind(row.source_kind),
                row.source_id,
                row.link_version,
                directory_changed=row.priority == _DIGEST_ONLY,
            )
            for row in rows
        ]

    # --- one source's input -------------------------------------------------------

    def load(self, principal_id: str, source: StaleSource) -> SourceInput:
        """The source's input through its kind's registered loader and, for a kind
        with a mention rule, the text the index embeds for it."""
        return self.load_many(principal_id, [source])[0]

    def load_many(self, principal_id: str, sources: Sequence[StaleSource]) -> list[SourceInput]:
        """Each source's input, in order: its loader's records or raw text, plus its
        indexed text (`chunks`), read for each kind in batches.

        A source no longer current in its kind's index reader has no text; its
        records are still read.
        """
        if any(source.kind not in RESOLVERS for source in sources):
            raise ValueError("source kind carries no entity links")
        context = capture_context(principal_id)
        wanted: dict[SemanticSourceKind, list[str]] = {}
        for source in sources:
            if source.kind in INDEX_TEXT_KINDS:
                wanted.setdefault(source.kind, []).append(source.source_id)
        texts: dict[tuple[SemanticSourceKind, str], tuple[str, ...]] = {}
        documents = SqlChunkRepository(self._connection)
        for kind, ids in wanted.items():
            unique = list(dict.fromkeys(ids))
            for start in range(0, len(unique), _TEXT_BATCH):
                for document in documents.load_sources(
                    principal_id, kind, unique[start : start + _TEXT_BATCH]
                ):
                    texts[(kind, document.source_id)] = tuple(
                        chunk.text for chunk in document_chunks(document)
                    )
        found: list[SourceInput] = []
        for source in sources:
            loader = LOADERS.get(source.kind)
            base = (
                loader(self._connection, context, source)
                if loader is not None
                else _input(context, source)
            )
            found.append(_with(base, chunks=texts.get((source.kind, source.source_id), ())))
        return found

    # --- read-only samples for the operator CLI -----------------------------------

    def indexed_sources(
        self, principal_id: str, kind: SemanticSourceKind, limit: int
    ) -> list[StaleSource]:
        """The newest `limit` indexed sources of `kind`, for a read-only dry run."""
        indexed = _indexed(capture_context(principal_id)).subquery("indexed")
        rows = self._connection.execute(
            select(indexed.c.source_id, indexed.c.source_version)
            .where(indexed.c.source_kind == kind.value)
            .order_by(indexed.c.item_time.desc().nulls_last(), indexed.c.source_id)
            .limit(limit)
        )
        return [StaleSource(kind, row.source_id, row.source_version) for row in rows]

    def mention_sample(
        self, principal_id: str, kind: SemanticSourceKind, limit: int
    ) -> list[tuple[str, tuple[tuple[str, str], ...]]]:
        """Up to `limit` sources of `kind` with mention links, spread by a hash of
        their id (deterministic), each with its `(entity_id, method)` mentions."""
        context = capture_context(principal_id)
        mentioned = (
            principal_scoped(select(links_table.c.source_id), links_table, context)
            .where(
                links_table.c.source_kind == kind.value,
                links_table.c.role == LinkRole.MENTION.value,
            )
            .distinct()
            .subquery("mentioned")
        )
        ids = [
            row.source_id
            for row in self._connection.execute(
                select(mentioned.c.source_id)
                .order_by(func.md5(mentioned.c.source_id), mentioned.c.source_id)
                .limit(limit)
            )
        ]
        held: dict[str, list[tuple[str, str]]] = {source_id: [] for source_id in ids}
        for start in range(0, len(ids), _BATCH):
            rows = self._connection.execute(
                principal_scoped(
                    select(links_table.c.source_id, links_table.c.entity_id, links_table.c.method),
                    links_table,
                    context,
                )
                .where(
                    links_table.c.source_kind == kind.value,
                    links_table.c.role == LinkRole.MENTION.value,
                    links_table.c.source_id.in_(ids[start : start + _BATCH]),
                )
                .order_by(links_table.c.source_id, links_table.c.entity_id)
            )
            for row in rows:
                held[row.source_id].append((row.entity_id, row.method))
        return [(source_id, tuple(held[source_id])) for source_id in ids]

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
        """Per linked kind: indexed sources, those with a link, distinct entities
        linked, and per role its links and distinct entities."""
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
        roles: dict[str, list[tuple[str, int, int]]] = {}
        for row in self._connection.execute(
            principal_scoped(
                select(
                    links_table.c.source_kind,
                    links_table.c.role,
                    func.count().label("links"),
                    func.count(func.distinct(links_table.c.entity_id)).label("entities"),
                ),
                links_table,
                context,
            )
            .where(in_index)
            .group_by(links_table.c.source_kind, links_table.c.role)
            .order_by(links_table.c.source_kind, links_table.c.role)
        ):
            roles.setdefault(row.source_kind, []).append(
                (row.role, int(row.links), int(row.entities))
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
                roles=tuple(roles.get(kind, ())),
            )
            for kind in _KIND_VALUES
        ]


# --- WP-ELR-2a: the read consumer ------------------------------------------------------


def _bounded(text: str | None, limit: int) -> str | None:
    """`text` with whitespace collapsed, at most `limit` characters (an ellipsis
    included), or `None` when nothing is left."""
    flat = " ".join((text or "").split())
    if not flat:
        return None
    if len(flat) <= limit:
        return flat
    return flat[: limit - 1].rstrip() + "…"


#: The kinds whose source carries a cheap human label, and the meeting-keyed ones.
_MAIL: Final = SemanticSourceKind.COMMUNICATION_MESSAGE.value
_MEETING_KEYED: Final = frozenset(
    {
        SemanticSourceKind.MEETING.value,
        SemanticSourceKind.MEETING_NOTE.value,
        SemanticSourceKind.MEETING_PREP.value,
    }
)
_TRANSCRIPT: Final = SemanticSourceKind.MEETING_TRANSCRIPT.value


class SqlEntityLinkReads(EntityLinkReadRepository):
    """`EntityLinkReadRepository` on one transaction's connection (WP-ELR-2a).

    Reads `source_entity_links`, the entity directory (`entities`), the index's
    `item_time` (`embedding_chunks`) for the order, and, for labels only, a
    message's `subject` or a Meeting's `title`. Never a body.
    """

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    def subject(self, principal_id: str, entity_id: str) -> EntityLinkSubject | None:
        row = self._connection.execute(
            principal_scoped(
                select(
                    entities.c.entity_id,
                    entities.c.display_name,
                    entities.c.entity_type,
                    entities.c.status,
                ).where(entities.c.entity_id == entity_id),
                entities,
                capture_context(principal_id),
            )
        ).first()
        if row is None:
            return None
        return EntityLinkSubject(
            entity_id=row.entity_id,
            display_name=row.display_name,
            entity_type=row.entity_type,
            status=row.status,
        )

    def _filtered(
        self,
        principal_id: str,
        entity_id: str,
        kinds: Sequence[str],
        roles: Sequence[str],
        withhold_remote: bool,
        *columns: ColumnElement[Any],
    ) -> Select[Any]:
        """The entity's links in `roles` and the admitted `kinds`, the remote
        withholding applied: counts and page read the same set."""
        statement = principal_scoped(
            select(*columns), links_table, capture_context(principal_id)
        ).where(
            links_table.c.entity_id == entity_id,
            links_table.c.role.in_(list(roles)),
            links_table.c.source_kind.in_(list(kinds)),
        )
        if withhold_remote:
            statement = statement.where(_not_withheld_remote(principal_id))
        return statement

    def link_counts(
        self,
        principal_id: str,
        entity_id: str,
        *,
        kinds: Sequence[str],
        roles: Sequence[str],
        withhold_remote: bool,
    ) -> tuple[tuple[str, str, int], ...]:
        if not roles or not kinds:
            return ()
        statement = (
            self._filtered(
                principal_id,
                entity_id,
                kinds,
                roles,
                withhold_remote,
                links_table.c.source_kind,
                links_table.c.role,
                func.count().label("links"),
            )
            .group_by(links_table.c.source_kind, links_table.c.role)
            .order_by(links_table.c.source_kind, links_table.c.role)
        )
        return tuple(
            (row.source_kind, row.role, int(row.links))
            for row in self._connection.execute(statement)
        )

    def link_page(
        self,
        principal_id: str,
        entity_id: str,
        *,
        kinds: Sequence[str],
        roles: Sequence[str],
        withhold_remote: bool,
        after: LinkPosition | None,
        limit: int,
        label_kinds: frozenset[str],
        label_chars: int,
    ) -> tuple[EntityLinkRow, ...]:
        if not roles or not kinds or limit < 1:
            return ()
        # The source's newest indexed item time: one primary-key prefix probe per
        # link of the filtered set. The order (and so the keyset) is by this time,
        # so it is computed for every link the filters admit before the window is
        # cut; it cannot move after the cut without changing the order. Cheap per
        # link (an index prefix of `embedding_chunks`), linear in the entity's
        # filtered link count (ops/runbooks/entity-links.md, "Consumers").
        item_time = (
            select(func.max(chunks.c.item_time))
            .where(
                matching_partition_criterion(chunks, links_table),
                chunks.c.source_kind == links_table.c.source_kind,
                chunks.c.source_id == links_table.c.source_id,
            )
            .scalar_subquery()
        )
        linked = self._filtered(
            principal_id,
            entity_id,
            kinds,
            roles,
            withhold_remote,
            links_table.c.source_kind,
            links_table.c.source_id,
            links_table.c.role,
            links_table.c.method,
            item_time.label("item_time"),
        ).subquery("linked")
        key = tuple_(linked.c.source_kind, linked.c.source_id, linked.c.role)
        statement = select(linked)
        if after is not None:
            later = key > tuple_(
                literal(after.source_kind, Text),
                literal(after.source_id, Text),
                literal(after.role, Text),
            )
            if after.item_time is None:
                statement = statement.where(linked.c.item_time.is_(None), later)
            else:
                statement = statement.where(
                    or_(
                        linked.c.item_time < after.item_time,
                        linked.c.item_time.is_(None),
                        and_(linked.c.item_time == after.item_time, later),
                    )
                )
        rows = self._connection.execute(
            statement.order_by(
                linked.c.item_time.desc().nulls_last(),
                linked.c.source_kind,
                linked.c.source_id,
                linked.c.role,
            ).limit(limit)
        ).all()
        labels = self._labels(
            principal_id,
            [(row.source_kind, row.source_id) for row in rows if row.source_kind in label_kinds],
        )
        return tuple(
            EntityLinkRow(
                source_kind=row.source_kind,
                source_id=row.source_id,
                role=row.role,
                method=row.method,
                item_time=row.item_time,
                label=_bounded(labels.get((row.source_kind, row.source_id)), label_chars),
            )
            for row in rows
        )

    def _labels(
        self, principal_id: str, sources: Sequence[tuple[str, str]]
    ) -> dict[tuple[str, str], str]:
        """A message's subject, a Meeting's (or its note's, prep's or transcript's) title."""
        context = capture_context(principal_id)
        mail = sorted({source_id for kind, source_id in sources if kind == _MAIL})
        meeting_ids = sorted({source_id for kind, source_id in sources if kind in _MEETING_KEYED})
        transcript_ids = sorted({source_id for kind, source_id in sources if kind == _TRANSCRIPT})
        found: dict[tuple[str, str], str] = {}
        if mail:
            messages = communication_messages
            for row in self._connection.execute(
                principal_scoped(
                    select(messages.c.message_id, messages.c.subject).where(
                        messages.c.message_id.in_(mail)
                    ),
                    messages,
                    context,
                )
            ):
                if row.subject:
                    found[(_MAIL, row.message_id)] = row.subject
        titles: dict[str, str] = {}
        if meeting_ids:
            for row in self._connection.execute(
                principal_scoped(
                    select(meetings.c.meeting_id, meetings.c.title).where(
                        meetings.c.meeting_id.in_(meeting_ids)
                    ),
                    meetings,
                    context,
                )
            ):
                titles[row.meeting_id] = row.title
        for kind, source_id in sources:
            if kind in _MEETING_KEYED and source_id in titles:
                found[(kind, source_id)] = titles[source_id]
        if transcript_ids:
            transcripts = meeting_transcripts
            for row in self._connection.execute(
                principal_scoped(
                    select(transcripts.c.transcript_id, meetings.c.title)
                    .select_from(
                        transcripts.join(
                            meetings,
                            and_(
                                matching_partition_criterion(meetings, transcripts),
                                meetings.c.meeting_id == transcripts.c.meeting_id,
                            ),
                        )
                    )
                    .where(transcripts.c.transcript_id.in_(transcript_ids)),
                    transcripts,
                    context,
                )
            ):
                found[(_TRANSCRIPT, row.transcript_id)] = row.title
        return found


def _not_withheld_remote(principal_id: str) -> ColumnElement[bool]:
    """A link that is not to a Knowledge Assertion withheld from remote callers
    (R6 section 5.2), the link-table twin of the semantic search's filter."""
    assertion = cast(Table, knowledge_assertions.alias("withheld_assertion"))
    withheld = (
        select(literal(1))
        .select_from(assertion)
        .where(
            matching_partition_criterion(assertion, links_table),
            assertion.c.assertion_id == links_table.c.source_id,
            assertion_withheld_remote(assertion, principal_id),
        )
        .exists()
    )
    return or_(links_table.c.source_kind != SemanticSourceKind.KNOWLEDGE_ASSERTION.value, ~withheld)

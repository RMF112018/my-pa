"""Persistence for the shared vector index (WP-LMR-1): source registry, chunk rows, `nearest`.

**The source registry.** `_READERS` holds one reader per indexed source kind: a
statement that yields, for one Principal, each *current* source with its
`source_id`, `source_version`, `item_time`, `project_id` and the raw columns its text
is made from, and a function that turns one such row into a
`domain.search.semantic_sources.SourceDocument`. The sweep first reads only the
identifying columns of every current source (cheap), compares them with what is
indexed, and then loads the text of just the sources it will index. Adding a kind is
one reader here and one chunking policy in the domain module.

**Current-version semantics, per kind** (the `source_version` that, when it moves,
re-indexes the source):

* `communication_message`: the stored searchable text's SHA-256 (the subject's when
  there is no text);
* `meeting`: `meetings.version`;
* `meeting_note` / `meeting_prep`: the highest-numbered version's id and the
  meeting's `version` (`<id>:m<version>`), keyed by the meeting;
* `meeting_transcript`: the `is_current` transcript's `version_number` and the
  meeting's `version` (`<n>:m<version>`), keyed by its `transcript_id` (a superseded
  transcript stops being current and its rows go). The meeting's version is part of
  each because the rows carry its title, Project and start time;
* `constraint`, `task`, `knowledge_assertion`: the row's `version`;
* `capture`: the current capture version's id and a prefix of its newest processing
  text's digest (a re-normalisation of the same version re-indexes it);
* `entity`: the row's `version` and an MD5 of the composed names and affiliations,
  because a name or affiliation edit need not bump the entity's own version;
* `intelligence_artifact`: the current artifact's content SHA-256;
* `schedule_activity`: the publication id of its Series' latest complete P6
  publication, keyed by the stable `schedule_activity_id` (else `series:activity_id`;
  `activity_id` is unique within a parser run, `a_p6_activity_id_is_unique_within_its_run`,
  and one run is accepted per publication);
* `project_document_passage` (WP-PDI-4): one admitted, current, captured PDI
  passage of a project whose CONTENT kind and semantic index are both enabled
  (`project_document_semantic_states.enabled`), read through the PDI store's own
  query-time guard (`project_documents.guarded_current_passages`: valid object,
  exact current eTag of the active INDEX head's live observation, no withholding,
  a native object's binding still verified), selected variant only. Keyed
  `<project_id>:<version_key>:<ordinal>` (immutable text: the version key
  derives from the payload), versioned by `PASSAGE_INDEX_VERSION`; a passage
  that stops being current vanishes from the set and its rows go;
* `standup_item` (WP-SUS-1): an item of its list's *current* snapshot (the newest
  with at least one item, by as-of date, export instant and id), keyed
  `<list_name>:<item_key>`, versioned by an MD5 of the indexed text and the item's
  `Modified` (as epoch seconds, whatever the session's time zone), so an unchanged item
  keeps its vectors across exports, a changed one is re-indexed, and an item no
  longer in the current export vanishes from the current set and its rows go.

**Rows.** Every statement is partitioned through `principal_scope`: reads through
`principal_scoped`, joins through `matching_partition_criterion`, deletes through
`partition_criterion`, inserts through `principal_bound_values`.

**Vectors** are stored as little-endian float32 `bytea` of `4 * dims` bytes,
L2-normalised before they are packed (`pack_vector`, `unpack_vector`); a big-endian
host byte-swaps on the way in and out.

**`nearest`.** No vector extension exists, so the score is computed here: the
prefiltered rows' vectors are read (over the binary protocol where the driver
offers it), decoded with `array('f')`, and, being L2-normalised (as is the query),
their dot product with the query is the cosine. The top `limit` are kept with a
bounded heap.
"""

from __future__ import annotations

import hashlib
import heapq
import math
import operator
import sys
from array import array
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, NamedTuple, cast

from sqlalchemy import (
    DateTime,
    String,
    Table,
    Text,
    and_,
    case,
    delete,
    distinct,
    false,
    func,
    insert,
    literal,
    literal_column,
    null,
    or_,
    select,
    tuple_,
    update,
)
from sqlalchemy import cast as sql_cast
from sqlalchemy.dialects.postgresql import aggregate_order_by as _aggregate_order_by
from sqlalchemy.engine import Connection, Row
from sqlalchemy.sql import ColumnElement, Select

from my_pa.domain.search.mail_project_links import (
    DETERMINISTIC_MAX_TIER,
    FILTER_MAX_PARTICIPANT_PROJECTS,
    PARTICIPANT_TIER,
)
from my_pa.domain.search.semantic_sources import (
    CALENDAR_MAIL_SUBJECT_PATTERN,
    PASSAGE_INDEX_VERSION,
    Chunk,
    SemanticSourceKind,
    SourceDocument,
    is_derived_mail,
)
from my_pa.infrastructure.persistence.knowledge_assertions import assertion_withheld_remote
from my_pa.infrastructure.persistence.principal_scope import (
    PrincipalContext,
    capture_context,
    matching_partition_criterion,
    partition_criterion,
    principal_bound_values,
    principal_scoped,
)
from my_pa.infrastructure.persistence.project_documents import guarded_current_passages
from my_pa.infrastructure.persistence.tables import (
    capture_processing_text,
    capture_versions,
    communication_messages,
    communication_project_links,
    embedding_chunks,
    entities,
    entity_names,
    entity_person_organization_affiliations,
    intelligence_artifacts,
    knowledge_assertions,
    meeting_note_versions,
    meeting_prep_versions,
    meeting_transcripts,
    meetings,
    project_constraints,
    project_document_semantic_states,
    schedule_p6_activities,
    schedule_publications,
    source_entity_links,
    standup_items,
    standup_list_snapshots,
    tasks,
)

__all__ = [
    "INDEXED_BY_REGISTRY",
    "ChunkScore",
    "NearestHit",
    "SourceScore",
    "SqlChunkRepository",
    "pack_vector",
    "unpack_vector",
]

chunks = embedding_chunks

#: Capture and assertion classifications the index never reads.
_EXCLUDED_CLASSIFICATIONS: Final = ("restricted_local", "synthetic_test")
#: Assertion lifecycles that are still in force.
_LIVE_ASSERTIONS: Final = ("active", "revalidation_required")
#: The schedule publication status of a finished import.
_COMPLETE: Final = "complete"
#: The P6 source formats (every format but the PDF one).
_PDF: Final = "pdf"
#: Typed NULLs for a source with no Project or no item time.
#: `aggregate_order_by`, typed. Its constructor is untyped at the declared
#: SQLAlchemy floor (2.0.32), where calling it directly fails `no-untyped-call`
#: under the CI `dependency-floor` mypy run; later releases type it.
aggregate_order_by = cast("Callable[..., ColumnElement[Any]]", _aggregate_order_by)

#: Whether this host must byte-swap to and from the stored little-endian floats.
_SWAP: Final = sys.byteorder != "little"


def pack_vector(vector: Sequence[float]) -> bytes:
    """`vector` L2-normalised and packed as little-endian float32 (`4 * dims` bytes)."""
    values = [float(value) for value in vector]
    norm = math.sqrt(math.fsum(value * value for value in values))
    if not values or not math.isfinite(norm) or norm == 0.0:
        raise ValueError("a stored vector is non-empty, finite and non-zero")
    packed = array("f", (value / norm for value in values))
    if _SWAP:
        packed.byteswap()
    return packed.tobytes()


def unpack_vector(data: bytes | memoryview, dims: int) -> array[float]:
    """The float32 vector stored in `data`, which must be exactly `4 * dims` bytes."""
    view = memoryview(data)
    if view.nbytes != 4 * dims:
        raise ValueError("a stored vector is 4 * dims bytes")
    vector = array("f")
    vector.frombytes(view)
    if _SWAP:
        vector.byteswap()
    return vector


_NO_PROJECT: Final = sql_cast(null(), Text)
#: The registry columns a WP-PDI-5 text cap never shortens.
_KEY_COLUMNS: Final = frozenset({"source_id", "source_version", "project_id"})
_NO_TIME: Final = sql_cast(null(), DateTime(timezone=True))
#: Rows per `IN (...)` when deleting or loading by identifier.
_ID_BATCH: Final = 500


@dataclass(frozen=True, slots=True)
class NearestHit:
    """One scored chunk: where it came from, how close it is, and its filters."""

    source_kind: str
    source_id: str
    source_version: str
    chunk_no: int
    score: float
    item_time: datetime | None
    project_id: str | None
    locator: Mapping[str, object] | None
    #: The SHA-256 of the text the chunk was embedded from (WP-LMR-2 checks a
    #: rebuilt snippet against it).
    text_digest: str = ""
    #: Whether the source is text this system generated itself.
    derived: bool = False


@dataclass(frozen=True, slots=True)
class SourceScore:
    """One source's best score against any of several query vectors (WP-LMR-3)."""

    source_kind: str
    source_id: str
    score: float


@dataclass(frozen=True, slots=True)
class ChunkScore:
    """One chunk of a source and its best score against several query vectors (WP-SUS-2)."""

    chunk_no: int
    score: float
    locator: Mapping[str, object] | None
    text_digest: str


@dataclass(frozen=True, slots=True)
class _Reader:
    """One source kind: its current-sources statement and how a row becomes a document."""

    statement: Callable[[PrincipalContext], Select[Any]]
    document: Callable[[Row[Any]], SourceDocument]
    #: Optional: an extra predicate on the reader's subquery that narrows a
    #: `load_sources` batch to indexable columns (the exact `source_id IN` still
    #: applies). Without it a computed source id filters only after every join.
    narrow: Callable[[Any, Sequence[str]], ColumnElement[bool]] | None = None


def _joined(*parts: str | None, separator: str = "\n\n") -> str:
    return separator.join(part.strip() for part in parts if part and part.strip())


# --- the readers -----------------------------------------------------------------------


def _messages(context: PrincipalContext) -> Select[Any]:
    m = communication_messages
    version = func.coalesce(
        m.c.search_text_sha256,
        func.encode(func.sha256(func.convert_to(func.coalesce(m.c.subject, ""), "UTF8")), "hex"),
    )
    return principal_scoped(
        select(
            m.c.message_id.label("source_id"),
            version.label("source_version"),
            m.c.message_time.label("item_time"),
            # WP-MPL: the one Project of the message's strongest deterministic link
            # tier, else NULL. Not part of the version, so a link change re-embeds
            # nothing: `set_message_projects` rewrites the column in place.
            message_chunk_project(m.c.message_id, m).label("project_id"),
            m.c.subject,
            m.c.search_text,
        ),
        m,
        context,
    ).where(
        _has_text(m.c.subject, m.c.search_text),
        # Calendar protocol mail is not indexed (`is_calendar_mail`); a row indexed
        # before this rule vanishes from the current set and the sweep removes it.
        ~func.coalesce(m.c.subject, "").op("~*", is_comparison=True)(CALENDAR_MAIL_SUBJECT_PATTERN),
    )


def _has_text(*columns: ColumnElement[Any]) -> ColumnElement[bool]:
    """At least one of the columns holds non-blank text."""
    return func.length(func.btrim(func.concat_ws("", *columns))) > 0


def _message_document(row: Row[Any]) -> SourceDocument:
    return SourceDocument(
        kind=SemanticSourceKind.COMMUNICATION_MESSAGE,
        source_id=row.source_id,
        source_version=row.source_version,
        title=row.subject,
        body=row.search_text or "",
        derived=is_derived_mail(row.subject),
        item_time=row.item_time,
        project_id=row.project_id,
    )


def message_chunk_project(message_id: ColumnElement[str], anchor: Table) -> ColumnElement[Any]:
    """WP-MPL: a message's chunk Project, correlated to `anchor`'s partition.

    The one Project of the message's strongest deterministic tier in
    `communication_project_links` (tiers above `DETERMINISTIC_MAX_TIER`, the
    reserved suggestion tiers, never count); NULL with no such link or when that
    tier names several Projects (ambiguous never guesses). The same rule as
    `domain.search.mail_project_links.chunk_project`.
    """
    link = cast(Table, communication_project_links.alias("chunk_project_link"))
    best = cast(Table, communication_project_links.alias("chunk_project_best"))
    best_tier = (
        select(func.min(best.c.tier))
        .where(
            # Correlated to the enclosing link row (the immediately enclosing
            # SELECT), which the outer predicate ties to the anchor.
            matching_partition_criterion(best, link),
            best.c.message_id == link.c.message_id,
            best.c.tier <= DETERMINISTIC_MAX_TIER,
        )
        .scalar_subquery()
    )
    return (
        select(
            case(
                (func.count(distinct(link.c.project_id)) == 1, func.min(link.c.project_id)),
                else_=_NO_PROJECT,
            )
        )
        .where(
            matching_partition_criterion(link, anchor),
            link.c.message_id == message_id,
            link.c.tier == best_tier,
        )
        .scalar_subquery()
    )


def _meetings(context: PrincipalContext) -> Select[Any]:
    return principal_scoped(
        select(
            meetings.c.meeting_id.label("source_id"),
            sql_cast(meetings.c.version, Text).label("source_version"),
            meetings.c.start_at.label("item_time"),
            meetings.c.project_id,
            meetings.c.title,
            meetings.c.description,
            meetings.c.location_text,
        ),
        meetings,
        context,
    )


def _meeting_document(row: Row[Any]) -> SourceDocument:
    return SourceDocument(
        kind=SemanticSourceKind.MEETING,
        source_id=row.source_id,
        source_version=row.source_version,
        title=row.title,
        body=_joined(row.description, row.location_text),
        derived=False,
        project_id=row.project_id,
        item_time=row.item_time,
    )


def _with_meeting_version(own: ColumnElement[Any]) -> ColumnElement[Any]:
    """`<own version>:m<meeting version>`: a note, prep or transcript carries its
    meeting's title, Project and start time, so a meeting edit must re-index it."""
    return func.concat(own, literal_column("':m'"), sql_cast(meetings.c.version, Text))


def _latest_meeting_version(versions: Table, id_column: str) -> Callable[[PrincipalContext], Any]:
    """The current (highest-numbered) note or prep version of each meeting."""

    def statement(context: PrincipalContext) -> Select[Any]:
        other = cast(Table, versions.alias(f"newer_{versions.name}"))
        newer = (
            select(literal(1))
            .where(
                matching_partition_criterion(other, versions),
                other.c.meeting_id == versions.c.meeting_id,
                other.c.version_number > versions.c.version_number,
            )
            .exists()
        )
        joined = versions.join(
            meetings,
            and_(
                matching_partition_criterion(meetings, versions),
                meetings.c.meeting_id == versions.c.meeting_id,
            ),
        )
        return principal_scoped(
            select(
                versions.c.meeting_id.label("source_id"),
                _with_meeting_version(versions.c[id_column]).label("source_version"),
                meetings.c.start_at.label("item_time"),
                meetings.c.project_id,
                meetings.c.title,
                versions.c.content_markdown,
            ).select_from(joined),
            versions,
            context,
        ).where(~newer)

    return statement


def _meeting_text_document(kind: SemanticSourceKind, *, derived: bool) -> Callable[..., Any]:
    def document(row: Row[Any]) -> SourceDocument:
        return SourceDocument(
            kind=kind,
            source_id=row.source_id,
            source_version=row.source_version,
            title=row.title,
            body=row.content_markdown,
            derived=derived,
            project_id=row.project_id,
            item_time=row.item_time,
        )

    return document


def _transcripts(context: PrincipalContext) -> Select[Any]:
    t = meeting_transcripts
    joined = t.join(
        meetings,
        and_(
            matching_partition_criterion(meetings, t),
            meetings.c.meeting_id == t.c.meeting_id,
        ),
    )
    return principal_scoped(
        select(
            t.c.transcript_id.label("source_id"),
            _with_meeting_version(sql_cast(t.c.version_number, Text)).label("source_version"),
            meetings.c.start_at.label("item_time"),
            meetings.c.project_id,
            t.c.content_text,
        ).select_from(joined),
        t,
        context,
    ).where(t.c.is_current)


def _transcript_document(row: Row[Any]) -> SourceDocument:
    return SourceDocument(
        kind=SemanticSourceKind.MEETING_TRANSCRIPT,
        source_id=row.source_id,
        source_version=row.source_version,
        title=None,
        body=row.content_text,
        derived=False,
        project_id=row.project_id,
        item_time=row.item_time,
    )


def _versioned(table: Table, id_column: str, *text_columns: str) -> Callable[..., Any]:
    """A table whose row carries its own `version`, `project_id` and `updated_at`."""

    def statement(context: PrincipalContext) -> Select[Any]:
        return principal_scoped(
            select(
                table.c[id_column].label("source_id"),
                sql_cast(table.c.version, Text).label("source_version"),
                table.c.updated_at.label("item_time"),
                table.c.project_id,
                *(table.c[name] for name in text_columns),
            ),
            table,
            context,
        )

    return statement


def _constraint_document(row: Row[Any]) -> SourceDocument:
    return SourceDocument(
        kind=SemanticSourceKind.CONSTRAINT,
        source_id=row.source_id,
        source_version=row.source_version,
        title=_joined(row.constraint_code, row.description, separator=" "),
        body=_joined(row.reference, row.current_update),
        derived=False,
        project_id=row.project_id,
        item_time=row.item_time,
    )


def _task_document(row: Row[Any]) -> SourceDocument:
    return SourceDocument(
        kind=SemanticSourceKind.TASK,
        source_id=row.source_id,
        source_version=row.source_version,
        title=row.title,
        body=row.description or "",
        derived=False,
        project_id=row.project_id,
        item_time=row.item_time,
    )


def _captures(context: PrincipalContext) -> Select[Any]:
    versions, texts = capture_versions, capture_processing_text
    newer_version = cast(Table, versions.alias("newer_capture_versions"))
    newer_text = cast(Table, texts.alias("newer_processing_text"))
    superseded = (
        select(literal(1))
        .where(
            matching_partition_criterion(newer_version, versions),
            newer_version.c.capture_id == versions.c.capture_id,
            newer_version.c.version_number > versions.c.version_number,
        )
        .exists()
    )
    renormalised = (
        select(literal(1))
        .where(
            newer_text.c.version_id == texts.c.version_id,
            tuple_(newer_text.c.created_at, newer_text.c.processing_text_id)
            > tuple_(texts.c.created_at, texts.c.processing_text_id),
        )
        .exists()
    )
    version = func.concat(versions.c.version_id, ":", func.left(texts.c.normalized_sha256, 16))
    return principal_scoped(
        select(
            versions.c.capture_id.label("source_id"),
            version.label("source_version"),
            func.coalesce(versions.c.occurred_at, versions.c.recorded_at).label("item_time"),
            _NO_PROJECT.label("project_id"),
            texts.c.normalized_text,
        ).select_from(versions.join(texts, texts.c.version_id == versions.c.version_id)),
        versions,
        context,
    ).where(
        ~superseded,
        ~renormalised,
        versions.c.classification.not_in(_EXCLUDED_CLASSIFICATIONS),
    )


def _capture_document(row: Row[Any]) -> SourceDocument:
    return SourceDocument(
        kind=SemanticSourceKind.CAPTURE,
        source_id=row.source_id,
        source_version=row.source_version,
        title=None,
        body=row.normalized_text,
        derived=False,
        item_time=row.item_time,
    )


def _entities(context: PrincipalContext) -> Select[Any]:
    names, affiliations = entity_names, entity_person_organization_affiliations
    organisation = cast(Table, entities.alias("affiliated_organisation"))
    name_text = (
        select(
            func.string_agg(
                names.c.display_value,
                aggregate_order_by(literal_column("'; '"), names.c.display_value),
            )
        )
        .where(
            partition_criterion(names, context),
            names.c.entity_id == entities.c.entity_id,
            names.c.state == "active",
        )
        .scalar_subquery()
    )
    affiliation_text = (
        select(
            func.string_agg(
                func.concat_ws(" at ", affiliations.c.job_title, organisation.c.display_name),
                aggregate_order_by(literal_column("'; '"), affiliations.c.affiliation_id),
            )
        )
        .select_from(
            affiliations.outerjoin(
                organisation,
                and_(
                    matching_partition_criterion(organisation, affiliations),
                    organisation.c.entity_id == affiliations.c.organization_entity_id,
                ),
            )
        )
        .where(
            partition_criterion(affiliations, context),
            affiliations.c.person_entity_id == entities.c.entity_id,
            affiliations.c.state == "active",
        )
        .scalar_subquery()
    )
    composed = func.concat_ws(
        "\n", entities.c.canonical_name, entities.c.display_name, name_text, affiliation_text
    )
    version = func.concat("v", entities.c.version, ":", func.md5(composed))
    return principal_scoped(
        select(
            entities.c.entity_id.label("source_id"),
            version.label("source_version"),
            entities.c.updated_at.label("item_time"),
            _NO_PROJECT.label("project_id"),
            entities.c.entity_type,
            entities.c.display_name,
            entities.c.canonical_name,
            name_text.label("name_text"),
            affiliation_text.label("affiliation_text"),
        ),
        entities,
        context,
    ).where(entities.c.status != "merged_redirect")


def _entity_document(row: Row[Any]) -> SourceDocument:
    names = row.canonical_name if row.canonical_name != row.display_name else None
    return SourceDocument(
        kind=SemanticSourceKind.ENTITY,
        source_id=row.source_id,
        source_version=row.source_version,
        title=f"{row.display_name} ({row.entity_type})",
        body=_joined(names, row.name_text, row.affiliation_text, separator="\n"),
        derived=False,
        item_time=row.item_time,
    )


def _assertions(context: PrincipalContext) -> Select[Any]:
    a = knowledge_assertions
    subject = cast(Table, entities.alias("assertion_subject"))
    joined = a.outerjoin(
        subject,
        and_(
            matching_partition_criterion(subject, a),
            subject.c.entity_id == a.c.subject_id,
        ),
    )
    return principal_scoped(
        select(
            a.c.assertion_id.label("source_id"),
            sql_cast(a.c.version, Text).label("source_version"),
            a.c.updated_at.label("item_time"),
            _NO_PROJECT.label("project_id"),
            a.c.predicate_code,
            a.c.value_text,
            a.c.value_datetime,
            a.c.subject_kind,
            func.coalesce(subject.c.display_name, a.c.subject_id).label("subject_name"),
        ).select_from(joined),
        a,
        context,
    ).where(
        a.c.lifecycle.in_(_LIVE_ASSERTIONS),
        a.c.classification.not_in(_EXCLUDED_CLASSIFICATIONS),
    )


def _assertion_document(row: Row[Any]) -> SourceDocument:
    value = row.value_text or (row.value_datetime.isoformat() if row.value_datetime else "")
    return SourceDocument(
        kind=SemanticSourceKind.KNOWLEDGE_ASSERTION,
        source_id=row.source_id,
        source_version=row.source_version,
        title=f"{row.subject_name} ({row.subject_kind}): {row.predicate_code.replace('_', ' ')}",
        body=value,
        derived=False,
        item_time=row.item_time,
    )


def _artifacts(context: PrincipalContext) -> Select[Any]:
    a = intelligence_artifacts
    return principal_scoped(
        select(
            a.c.artifact_id.label("source_id"),
            a.c.content_sha256.label("source_version"),
            a.c.generated_at.label("item_time"),
            _NO_PROJECT.label("project_id"),
            a.c.title,
            a.c.body_markdown,
        ),
        a,
        context,
    ).where(a.c.is_current)


def _artifact_document(row: Row[Any]) -> SourceDocument:
    return SourceDocument(
        kind=SemanticSourceKind.INTELLIGENCE_ARTIFACT,
        source_id=row.source_id,
        source_version=row.source_version,
        title=row.title,
        body=row.body_markdown,
        derived=True,
        item_time=row.item_time,
    )


def _data_date(publications: Table) -> ColumnElement[Any]:
    """A publication's data date, with "none" ordering before every date."""
    return func.coalesce(publications.c.data_date, literal_column("'-infinity'::date"))


def _activities(context: PrincipalContext) -> Select[Any]:
    pubs, acts = schedule_publications, schedule_p6_activities
    newer = cast(Table, pubs.alias("newer_publications"))
    superseded = (
        select(literal(1))
        .where(
            matching_partition_criterion(newer, pubs),
            newer.c.series_id == pubs.c.series_id,
            newer.c.status == _COMPLETE,
            newer.c.source_format != _PDF,
            tuple_(_data_date(newer), newer.c.admitted_at, newer.c.publication_id)
            > tuple_(_data_date(pubs), pubs.c.admitted_at, pubs.c.publication_id),
        )
        .exists()
    )
    source_id = func.coalesce(
        acts.c.schedule_activity_id, func.concat(acts.c.series_id, ":", acts.c.activity_id)
    )
    joined = acts.join(
        pubs,
        and_(
            matching_partition_criterion(pubs, acts),
            pubs.c.publication_id == acts.c.publication_id,
            pubs.c.accepted_parser_run_id == acts.c.parser_run_id,
        ),
    )
    return principal_scoped(
        select(
            source_id.label("source_id"),
            pubs.c.publication_id.label("source_version"),
            _NO_TIME.label("item_time"),
            acts.c.project_id,
            acts.c.activity_id,
            acts.c.activity_name,
            acts.c.wbs_path,
        ).select_from(joined),
        acts,
        context,
    ).where(pubs.c.status == _COMPLETE, pubs.c.source_format != _PDF, ~superseded)


def _activity_document(row: Row[Any]) -> SourceDocument:
    return SourceDocument(
        kind=SemanticSourceKind.SCHEDULE_ACTIVITY,
        source_id=row.source_id,
        source_version=row.source_version,
        title=_joined(row.activity_id, row.activity_name, separator=" "),
        body=" / ".join(str(part) for part in row.wbs_path or ()),
        derived=False,
        project_id=row.project_id,
    )


def _standup_items(context: PrincipalContext) -> Select[Any]:
    snaps, rows = standup_list_snapshots, standup_items
    newer = cast(Table, snaps.alias("newer_standup_snapshots"))
    superseded = (
        select(literal(1))
        .where(
            matching_partition_criterion(newer, snaps),
            newer.c.list_name == snaps.c.list_name,
            # A snapshot with no item never supersedes one (it is never current).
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
    version = func.md5(
        func.concat(
            func.coalesce(rows.c.title, ""),
            literal("\x1f"),
            func.coalesce(rows.c.latest_update, ""),
            literal("\x1f"),
            func.coalesce(rows.c.blocker, ""),
            literal("\x1f"),
            # Epoch seconds, not the timestamp's text: independent of the session's
            # TimeZone setting.
            func.coalesce(sql_cast(func.extract("epoch", rows.c.modified_at), Text), ""),
        )
    )
    return principal_scoped(
        select(
            func.concat(snaps.c.list_name, ":", rows.c.item_key).label("source_id"),
            version.label("source_version"),
            func.coalesce(rows.c.modified_at, snaps.c.exported_at).label("item_time"),
            _NO_PROJECT.label("project_id"),
            rows.c.title,
            rows.c.latest_update,
            rows.c.blocker,
        ).select_from(joined),
        rows,
        context,
    ).where(
        ~superseded,
        _has_text(rows.c.title, rows.c.latest_update, rows.c.blocker),
    )


def _standup_item_document(row: Row[Any]) -> SourceDocument:
    blocker = f"Blocker / help needed: {row.blocker.strip()}" if row.blocker else None
    return SourceDocument(
        kind=SemanticSourceKind.STANDUP_ITEM,
        source_id=row.source_id,
        source_version=row.source_version,
        title=row.title,
        body=_joined(row.latest_update, blocker),
        derived=False,
        item_time=row.item_time,
    )


def _project_document_passages(context: PrincipalContext) -> Select[Any]:
    """WP-PDI-4: current eligible passages of semantic-enabled projects (module docstring)."""
    principal_id = context.capture_principal_id
    if principal_id is None:  # pragma: no cover - every reader runs under capture_context
        raise ValueError("a capture-plane Principal is required")
    inner = guarded_current_passages(principal_id, None, selected_only=True).subquery()
    states = project_document_semantic_states
    enabled = (
        select(states.c.project_id)
        .where(
            partition_criterion(states, context),
            states.c.project_id == inner.c.project_id,
            states.c.enabled.is_(True),
        )
        .exists()
    )
    return select(
        func.concat(
            inner.c.project_id, ":", inner.c.version_key, ":", sql_cast(inner.c.ordinal, Text)
        ).label("source_id"),
        literal(PASSAGE_INDEX_VERSION).label("source_version"),
        inner.c.source_verified_utc.label("item_time"),
        inner.c.project_id,
        inner.c.version_key,
        inner.c.locator,
        inner.c.ordinal,
        inner.c.extraction_profile,
        inner.c.text,
    ).where(enabled, func.length(func.btrim(inner.c.text)) > 0)


def _project_document_passage_batch(inner: Any, source_ids: Sequence[str]) -> ColumnElement[bool]:  # noqa: ANN401
    """Narrow a batch to its version keys (indexed), so a batch is not a full scan."""
    keys = sorted({part[1] for part in (s.split(":") for s in source_ids) if len(part) == 3})
    narrowed: ColumnElement[bool] = inner.c.version_key.in_(keys)
    return narrowed


def _project_document_passage_document(row: Row[Any]) -> SourceDocument:
    return SourceDocument(
        kind=SemanticSourceKind.PROJECT_DOCUMENT_PASSAGE,
        source_id=row.source_id,
        source_version=row.source_version,
        title=None,
        body=row.text,
        derived=False,
        project_id=row.project_id,
        item_time=row.item_time,
        locator={
            "locator": row.locator,
            "ordinal": row.ordinal,
            "extraction_profile": row.extraction_profile,
        },
    )


#: The source registry: one reader per indexed kind (see the module docstring).
_READERS: Final[Mapping[SemanticSourceKind, _Reader]] = {
    SemanticSourceKind.COMMUNICATION_MESSAGE: _Reader(_messages, _message_document),
    SemanticSourceKind.MEETING: _Reader(_meetings, _meeting_document),
    SemanticSourceKind.MEETING_NOTE: _Reader(
        _latest_meeting_version(meeting_note_versions, "note_version_id"),
        _meeting_text_document(SemanticSourceKind.MEETING_NOTE, derived=False),
    ),
    SemanticSourceKind.MEETING_PREP: _Reader(
        _latest_meeting_version(meeting_prep_versions, "prep_version_id"),
        _meeting_text_document(SemanticSourceKind.MEETING_PREP, derived=True),
    ),
    SemanticSourceKind.MEETING_TRANSCRIPT: _Reader(_transcripts, _transcript_document),
    SemanticSourceKind.CONSTRAINT: _Reader(
        _versioned(
            project_constraints,
            "constraint_id",
            "constraint_code",
            "description",
            "reference",
            "current_update",
        ),
        _constraint_document,
    ),
    SemanticSourceKind.TASK: _Reader(
        _versioned(tasks, "task_id", "title", "description"), _task_document
    ),
    SemanticSourceKind.CAPTURE: _Reader(_captures, _capture_document),
    SemanticSourceKind.ENTITY: _Reader(_entities, _entity_document),
    SemanticSourceKind.KNOWLEDGE_ASSERTION: _Reader(_assertions, _assertion_document),
    SemanticSourceKind.INTELLIGENCE_ARTIFACT: _Reader(_artifacts, _artifact_document),
    SemanticSourceKind.SCHEDULE_ACTIVITY: _Reader(_activities, _activity_document),
    SemanticSourceKind.STANDUP_ITEM: _Reader(_standup_items, _standup_item_document),
    SemanticSourceKind.PROJECT_DOCUMENT_PASSAGE: _Reader(
        _project_document_passages,
        _project_document_passage_document,
        _project_document_passage_batch,
    ),
}

#: The kinds the registry can read, for the guard that it matches the domain's list.
INDEXED_BY_REGISTRY: Final = frozenset(_READERS)


def _batches(values: Sequence[str]) -> Iterable[Sequence[str]]:
    for start in range(0, len(values), _ID_BATCH):
        yield values[start : start + _ID_BATCH]


def text_digest(text: str) -> str:
    """The SHA-256 of the exact indexed text, lowercase hex."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class SqlChunkRepository:
    """The vector index over one `Connection` (one transaction), partitioned per call."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    # --- the sources ---------------------------------------------------------------

    def current_sources(self, principal_id: str, kind: SemanticSourceKind) -> list[tuple[str, str]]:
        """Every current source of `kind` as `(source_id, source_version)`, newest first."""
        inner = _READERS[kind].statement(capture_context(principal_id)).subquery()
        rows = self._connection.execute(
            select(inner.c.source_id, inner.c.source_version).order_by(
                inner.c.item_time.desc().nulls_last(), inner.c.source_id
            )
        ).all()
        return [(row.source_id, row.source_version) for row in rows]

    def load_sources(
        self,
        principal_id: str,
        kind: SemanticSourceKind,
        source_ids: Sequence[str],
        *,
        remote: bool = False,
    ) -> list[SourceDocument]:
        """The current documents of the named sources (absent ones are simply missing).

        `remote` (WP-LMR-2, a search snippet for a remote caller) applies R6
        section 5.2's withholding to knowledge assertions: a withheld one is absent.
        """
        reader = _READERS[kind]
        documents: list[SourceDocument] = []
        for batch in _batches(source_ids):
            statement = reader.statement(capture_context(principal_id))
            if remote and kind is SemanticSourceKind.KNOWLEDGE_ASSERTION:
                statement = statement.where(
                    ~assertion_withheld_remote(knowledge_assertions, principal_id)
                )
            inner = statement.subquery()
            narrowed = () if reader.narrow is None else (reader.narrow(inner, batch),)
            rows = self._connection.execute(
                select(inner).where(inner.c.source_id.in_(list(batch)), *narrowed)
            ).all()
            documents.extend(reader.document(row) for row in rows)
        return documents

    def project_sources(
        self,
        principal_id: str,
        kind: SemanticSourceKind,
        project_id: str,
        *,
        limit: int,
        source_ids: Sequence[str] | None = None,
        max_chars: int | None = None,
    ) -> list[SourceDocument]:
        """WP-PDI-5: up to `limit` current sources of `kind` whose own Project is `project_id`.

        The reader's own Project column decides (a message's is its one strongest
        deterministic WP-MPL link), in source id order; a source of another
        Project, or of none, is never returned. `source_ids` narrows to those ids
        (a read-time recheck of stored links).
        """
        reader = _READERS[kind]
        inner = reader.statement(capture_context(principal_id)).subquery()
        narrowed = () if source_ids is None else (inner.c.source_id.in_(list(source_ids)),)
        columns = [
            func.left(column, max_chars).label(column.name)
            if max_chars is not None
            and isinstance(column.type, String)
            and column.name not in _KEY_COLUMNS
            else column
            for column in inner.c
        ]
        rows = self._connection.execute(
            select(*columns)
            .where(inner.c.project_id == project_id, *narrowed)
            .order_by(inner.c.source_id)
            .limit(limit)
        ).all()
        return [reader.document(row) for row in rows]

    def project_source_versions(
        self,
        principal_id: str,
        kind: SemanticSourceKind,
        project_id: str,
        *,
        limit: int,
    ) -> list[tuple[str, str]]:
        """WP-PDI-5: `(source id, version)` of up to `limit` sources of `kind` whose own
        Project is `project_id`, in source id order (no text: a change probe)."""
        reader = _READERS[kind]
        inner = reader.statement(capture_context(principal_id)).subquery()
        rows = self._connection.execute(
            select(inner.c.source_id, inner.c.source_version)
            .where(inner.c.project_id == project_id)
            .order_by(inner.c.source_id)
            .limit(limit)
        ).all()
        return [(str(row.source_id), str(row.source_version)) for row in rows]

    # --- the index -----------------------------------------------------------------

    def indexed_versions(
        self, principal_id: str, kind: SemanticSourceKind, model: str
    ) -> dict[str, set[tuple[str, str]]]:
        """What is indexed for `kind` under `model`: source id -> {(version, chunking)}."""
        rows = self._connection.execute(
            principal_scoped(
                select(chunks.c.source_id, chunks.c.source_version, chunks.c.chunking_version)
                .distinct()
                .where(chunks.c.source_kind == kind.value, chunks.c.model == model),
                chunks,
                capture_context(principal_id),
            )
        ).all()
        found: dict[str, set[tuple[str, str]]] = {}
        for row in rows:
            found.setdefault(row.source_id, set()).add((row.source_version, row.chunking_version))
        return found

    def delete_sources(
        self,
        principal_id: str,
        kind: SemanticSourceKind,
        model: str | None,
        source_ids: Sequence[str],
    ) -> int:
        """Remove every chunk of the named sources under `model` (`None`: every model)."""
        removed = 0
        context = capture_context(principal_id)
        for batch in _batches(source_ids):
            statement = delete(chunks).where(
                partition_criterion(chunks, context),
                chunks.c.source_kind == kind.value,
                chunks.c.source_id.in_(list(batch)),
            )
            if model is not None:
                statement = statement.where(chunks.c.model == model)
            removed += self._connection.execute(statement).rowcount
        return removed

    def delete_other_models(
        self,
        principal_id: str,
        model: str,
        *,
        kinds: Sequence[SemanticSourceKind] | None = None,
    ) -> int:
        """Remove every chunk under any model but `model` (of `kinds` only, when named)."""
        statement = delete(chunks).where(
            partition_criterion(chunks, capture_context(principal_id)),
            chunks.c.model != model,
        )
        if kinds is not None:
            statement = statement.where(chunks.c.source_kind.in_([kind.value for kind in kinds]))
        return self._connection.execute(statement).rowcount

    def delete_kind(self, principal_id: str, kind: SemanticSourceKind) -> int:
        """Remove every chunk of `kind` under any model; returns the rows removed."""
        result = self._connection.execute(
            delete(chunks).where(
                partition_criterion(chunks, capture_context(principal_id)),
                chunks.c.source_kind == kind.value,
            )
        )
        return result.rowcount

    def replace_source(
        self,
        principal_id: str,
        document: SourceDocument,
        pieces: Sequence[Chunk],
        vectors: Sequence[Sequence[float]],
        *,
        model: str,
        chunking_version: str,
        at: datetime,
    ) -> int:
        """Index one source version: drop its rows under `model`, insert one per chunk."""
        if len(pieces) != len(vectors):
            raise ValueError("one vector per chunk")
        context = capture_context(principal_id)
        self._connection.execute(
            delete(chunks).where(
                partition_criterion(chunks, context),
                chunks.c.source_kind == document.kind.value,
                chunks.c.source_id == document.source_id,
                chunks.c.model == model,
            )
        )
        if not pieces:
            return 0
        values = [
            principal_bound_values(
                {
                    "source_kind": document.kind.value,
                    "source_id": document.source_id,
                    "source_version": document.source_version,
                    "chunk_no": piece.chunk_no,
                    "model": model,
                    "dims": len(vector),
                    "vector": pack_vector(vector),
                    "text_digest": text_digest(piece.text),
                    "derived": document.derived,
                    "project_id": document.project_id,
                    "item_time": document.item_time,
                    "chunking_version": chunking_version,
                    "created_at": at,
                    # Omitted rather than bound to `None` when absent: a bound `None`
                    # on bare `JSONB` stores a JSON null, not SQL NULL.
                    **({"locator": dict(piece.locator)} if piece.locator is not None else {}),
                },
                chunks,
                context,
            )
            for piece, vector in zip(pieces, vectors, strict=True)
        ]
        # One statement per key set, because an executemany binds one shape.
        for with_locator in (True, False):
            group = [row for row in values if ("locator" in row) is with_locator]
            if group:
                self._connection.execute(insert(chunks), group)
        return len(pieces)

    def vectors_for_digests(
        self, principal_id: str, kind: SemanticSourceKind, model: str, digests: Sequence[str]
    ) -> dict[str, tuple[float, ...]]:
        """WP-PDI-4: a stored vector of `kind` under `model` for each text digest found.

        Lawful identical-byte reuse: the same Principal's chunk of exactly the same
        text (SHA-256) under the same model already has its vector, so the sweep
        copies it into the new source's own row instead of asking the model again.
        Only the vector is reused; the new row keeps its own source id, version,
        project and locator.
        """
        found: dict[str, tuple[float, ...]] = {}
        for batch in _batches(sorted(set(digests))):
            rows = self._connection.execute(
                principal_scoped(
                    select(chunks.c.text_digest, chunks.c.dims, chunks.c.vector)
                    .distinct(chunks.c.text_digest)
                    .order_by(chunks.c.text_digest, chunks.c.source_id, chunks.c.chunk_no),
                    chunks,
                    capture_context(principal_id),
                ).where(
                    chunks.c.source_kind == kind.value,
                    chunks.c.model == model,
                    chunks.c.text_digest.in_(list(batch)),
                )
            ).all()
            found.update(
                {row.text_digest: tuple(unpack_vector(row.vector, row.dims)) for row in rows}
            )
        return found

    def current_versions(
        self, principal_id: str, kind: SemanticSourceKind, source_ids: Sequence[str]
    ) -> dict[str, str]:
        """The current version of each named source of `kind` (absent ones are missing)."""
        found: dict[str, str] = {}
        for batch in _batches(list(source_ids)):
            inner = _READERS[kind].statement(capture_context(principal_id)).subquery()
            rows = self._connection.execute(
                select(inner.c.source_id, inner.c.source_version).where(
                    inner.c.source_id.in_(list(batch))
                )
            ).all()
            found.update({row.source_id: row.source_version for row in rows})
        return found

    def set_message_projects(self, principal_id: str, wanted: Mapping[str, str | None]) -> int:
        """WP-MPL: set the named messages' chunk `project_id`, in place; chunks changed.

        A metadata-only update: no vector, version or text changes, so nothing is
        re-embedded. Only chunks whose stored value differs are written, one
        statement per target Project (NULL included) per batch of messages.
        """
        context = capture_context(principal_id)
        by_target: dict[str | None, list[str]] = {}
        for source_id, project_id in wanted.items():
            by_target.setdefault(project_id, []).append(source_id)
        changed = 0
        for project_id, source_ids in sorted(by_target.items(), key=lambda item: item[0] or ""):
            for batch in _batches(sorted(source_ids)):
                changed += self._connection.execute(
                    update(chunks)
                    .where(
                        partition_criterion(chunks, context),
                        chunks.c.source_kind == SemanticSourceKind.COMMUNICATION_MESSAGE.value,
                        chunks.c.source_id.in_(list(batch)),
                        chunks.c.project_id.is_distinct_from(project_id),
                    )
                    .values(project_id=project_id)
                ).rowcount
        return changed

    def message_project_coverage(self, principal_id: str) -> tuple[int, int]:
        """WP-MPL: (indexed messages, indexed messages whose chunks carry a Project)."""
        rows = self._connection.execute(
            principal_scoped(
                select(
                    func.count(distinct(chunks.c.source_id)),
                    func.count(distinct(chunks.c.source_id)).filter(
                        chunks.c.project_id.is_not(None)
                    ),
                ),
                chunks,
                capture_context(principal_id),
            ).where(chunks.c.source_kind == SemanticSourceKind.COMMUNICATION_MESSAGE.value)
        ).one()
        return int(rows[0]), int(rows[1])

    def source_vectors(
        self,
        principal_id: str,
        kind: SemanticSourceKind,
        source_id: str,
        source_version: str,
        *,
        model: str,
    ) -> list[tuple[float, ...]]:
        """The stored vectors of one source version under `model`, in chunk order.

        WP-LMR-3 reads a message's own vectors back instead of asking the model for
        them again; an empty list means the version is not indexed (yet).
        """
        rows = self._connection.execute(
            principal_scoped(
                select(chunks.c.dims, chunks.c.vector),
                chunks,
                capture_context(principal_id),
            )
            .where(
                chunks.c.source_kind == kind.value,
                chunks.c.source_id == source_id,
                chunks.c.source_version == source_version,
                chunks.c.model == model,
            )
            .order_by(chunks.c.chunk_no)
        ).all()
        return [tuple(unpack_vector(row.vector, row.dims)) for row in rows]

    def nearest(
        self,
        principal_id: str,
        query_vector: Sequence[float],
        *,
        model: str,
        source_kinds: Sequence[SemanticSourceKind],
        project_id: str | None = None,
        from_utc: datetime | None = None,
        to_utc: datetime | None = None,
        include_derived: bool = False,
        limit: int = 10,
        best_per_source: bool = False,
        remote: bool = False,
        entity_ids: Sequence[str] | None = None,
        link_roles: Sequence[str] | None = None,
    ) -> list[NearestHit]:
        """The `limit` chunks closest to `query_vector` (cosine; both sides normalised).

        Kind, model, Project, time and derived are prefiltered in SQL. With
        `best_per_source` (WP-LMR-2) only each source's best chunk competes, so the
        answer is the `limit` closest *sources*. With `remote`, a Knowledge
        Assertion that is `withheld_remote` (R6 section 5.2) is filtered here too,
        so it neither takes a candidate place nor counts as a stale drop. Equal
        scores are ordered by (kind, source, chunk), at the cutoff as well.

        WP-ELR-2a: with `entity_ids`, only chunks whose source the derived link
        table links, for the same Principal, to any of them under one of
        `link_roles` (an `EXISTS` prefilter); `None` adds no predicate at all.
        """
        if not query_vector:
            return []
        return self._ranked(
            principal_id,
            (query_vector,),
            model=model,
            source_kinds=source_kinds,
            project_id=project_id,
            from_utc=from_utc,
            to_utc=to_utc,
            include_derived=include_derived,
            limit=limit,
            best_per_source=best_per_source,
            remote=remote,
            entity_ids=entity_ids,
            link_roles=link_roles,
        )[0]

    def nearest_many(
        self,
        principal_id: str,
        query_vectors: Sequence[Sequence[float]],
        *,
        model: str,
        source_kinds: Sequence[SemanticSourceKind],
        project_id: str | None = None,
        from_utc: datetime | None = None,
        to_utc: datetime | None = None,
        include_derived: bool = False,
        limit: int = 10,
        best_per_source: bool = False,
        remote: bool = False,
        entity_ids: Sequence[str] | None = None,
        link_roles: Sequence[str] | None = None,
    ) -> list[list[NearestHit]]:
        """`nearest` for several query vectors of one dimension, in one pass over the index.

        PREPLOOP WP3: the planner ranks every topic of a plan at once, so the
        prefiltered rows are read and decoded once rather than once per topic.
        Each query's answer is exactly what `nearest` answers for it alone.
        """
        return self._ranked(
            principal_id,
            query_vectors,
            model=model,
            source_kinds=source_kinds,
            project_id=project_id,
            from_utc=from_utc,
            to_utc=to_utc,
            include_derived=include_derived,
            limit=limit,
            best_per_source=best_per_source,
            remote=remote,
            entity_ids=entity_ids,
            link_roles=link_roles,
        )

    def _ranked(
        self,
        principal_id: str,
        query_vectors: Sequence[Sequence[float]],
        *,
        model: str,
        source_kinds: Sequence[SemanticSourceKind],
        project_id: str | None,
        from_utc: datetime | None,
        to_utc: datetime | None,
        include_derived: bool,
        limit: int,
        best_per_source: bool,
        remote: bool,
        entity_ids: Sequence[str] | None = None,
        link_roles: Sequence[str] | None = None,
    ) -> list[list[NearestHit]]:
        """The one scorer behind `nearest` and `nearest_many`."""
        answers: list[list[NearestHit]] = [[] for _ in query_vectors]
        if limit < 1 or not source_kinds or not query_vectors:
            return answers
        dims = len(query_vectors[0])
        if dims == 0 or any(len(vector) != dims for vector in query_vectors):
            return answers
        statement = principal_scoped(
            select(
                chunks.c.source_kind,
                chunks.c.source_id,
                chunks.c.chunk_no,
                chunks.c.dims,
                chunks.c.vector,
            ),
            chunks,
            capture_context(principal_id),
        ).where(
            chunks.c.source_kind.in_([kind.value for kind in source_kinds]),
            chunks.c.model == model,
            chunks.c.dims == dims,
        )
        if project_id is not None:
            statement = statement.where(
                or_(chunks.c.project_id == project_id, _mail_linked_to((project_id,)))
            )
        if from_utc is not None:
            statement = statement.where(chunks.c.item_time >= from_utc)
        if to_utc is not None:
            statement = statement.where(chunks.c.item_time < to_utc)
        if not include_derived:
            statement = statement.where(chunks.c.derived == false())
        if remote and SemanticSourceKind.KNOWLEDGE_ASSERTION in source_kinds:
            statement = statement.where(_not_withheld_remote(principal_id))
        if entity_ids is not None:
            statement = statement.where(_linked_to(entity_ids, link_roles or ()))
        queries = [unpack_vector(pack_vector(vector), dims) for vector in query_vectors]
        mul = operator.mul
        # Only the score and the chunk's coordinates are kept, never the row with
        # its vector, so best-per-source holds one small tuple per source.
        # With best-per-source each query holds one tuple per source as it streams.
        scored: list[list[_Scored]] = [[] for _ in queries]
        best: list[dict[tuple[str, str], _Scored]] = [{} for _ in queries]
        for row in self._connection.execute(statement):
            vector = unpack_vector(row.vector, row.dims)
            for index, query in enumerate(queries):
                item = _Scored(
                    -sum(map(mul, query, vector)), row.source_kind, row.source_id, row.chunk_no
                )
                if not best_per_source:
                    scored[index].append(item)
                    continue
                key = (item.source_kind, item.source_id)
                held = best[index].get(key)
                if held is None or item < held:
                    best[index][key] = item
        # A total order (score, then kind, source, chunk), so ties at the cutoff
        # are decided the same way every time.
        picks = [
            heapq.nsmallest(limit, best[index].values() if best_per_source else scored[index])
            for index in range(len(queries))
        ]
        chosen = {
            (pick.source_kind, pick.source_id, pick.chunk_no): pick for own in picks for pick in own
        }
        if not chosen:
            return answers
        details = self._chunk_details(principal_id, model, list(chosen.values()))
        for index, own in enumerate(picks):
            answers[index] = [
                NearestHit(
                    source_kind=pick.source_kind,
                    source_id=pick.source_id,
                    source_version=detail.source_version,
                    chunk_no=pick.chunk_no,
                    score=-pick.negative_score,
                    item_time=detail.item_time,
                    project_id=detail.project_id,
                    locator=detail.locator,
                    text_digest=detail.text_digest,
                    derived=detail.derived,
                )
                for pick in own
                if (detail := details.get((pick.source_kind, pick.source_id, pick.chunk_no)))
                is not None
            ]
        return answers

    def nearest_sources(
        self,
        principal_id: str,
        query_vectors: Sequence[Sequence[float]],
        *,
        model: str,
        source_kinds: Sequence[SemanticSourceKind],
        project_ids: Sequence[str],
    ) -> list[SourceScore]:
        """Each source's best score against any query vector, in one read (WP-LMR-3).

        The semantic signal sweep's read: the chunks of `source_kinds` in
        `project_ids` (for mail, also a message the Project filter finds under one of
        them, `_mail_linked_to`, WP-MPL), under `model`, read once and scored against every query
        vector in memory, keeping each source's best chunk score. The same answer as
        `nearest(..., best_per_source=True)` per project and per query vector,
        maximised by source, without reading a chunk more than once. Same prefilters
        as `nearest`: matching dims, derived text excluded. Best first, ties by
        (kind, source).
        """
        queries = [
            unpack_vector(pack_vector(vector), len(vector)) for vector in query_vectors if vector
        ]
        if not queries or not source_kinds or not project_ids:
            return []
        dims = {len(query) for query in queries}
        statement = principal_scoped(
            select(chunks.c.source_kind, chunks.c.source_id, chunks.c.dims, chunks.c.vector),
            chunks,
            capture_context(principal_id),
        ).where(
            chunks.c.source_kind.in_([kind.value for kind in source_kinds]),
            chunks.c.model == model,
            chunks.c.dims.in_(sorted(dims)),
            # The same Project predicate as `nearest` (WP-MPL): the chunk's own
            # column, or, for mail, any deterministic link to one of the Projects.
            or_(chunks.c.project_id.in_(list(project_ids)), _mail_linked_to(project_ids)),
            chunks.c.derived == false(),
        )
        mul = operator.mul
        best: dict[tuple[str, str], float] = {}
        for row in self._connection.execute(statement):
            stored = unpack_vector(row.vector, row.dims)
            for query in queries:
                if len(query) != row.dims:
                    continue
                score = sum(map(mul, query, stored))
                key = (row.source_kind, row.source_id)
                if score > best.get(key, -math.inf):
                    best[key] = score
        return [
            SourceScore(source_kind=kind, source_id=source_id, score=score)
            for (kind, source_id), score in sorted(
                best.items(), key=lambda item: (-item[1], item[0])
            )
        ]

    def current_vectors(
        self,
        principal_id: str,
        kind: SemanticSourceKind,
        source_ids: Sequence[str],
        *,
        model: str,
    ) -> dict[str, list[tuple[float, ...]]]:
        """The stored vectors of each named source's current version under `model` (WP-SUS-2).

        `source_vectors` for many sources in one batched read per 500 identifiers: a
        source absent from the answer is not current, or its current version is not
        indexed (yet) under `model`. Vectors in chunk order.
        """
        versions = self.current_versions(principal_id, kind, source_ids)
        found: dict[str, list[tuple[float, ...]]] = {}
        for batch in _batches(sorted(versions)):
            rows = self._connection.execute(
                principal_scoped(
                    select(chunks.c.source_id, chunks.c.dims, chunks.c.vector),
                    chunks,
                    capture_context(principal_id),
                )
                .where(
                    chunks.c.source_kind == kind.value,
                    chunks.c.model == model,
                    tuple_(chunks.c.source_id, chunks.c.source_version).in_(
                        [(source_id, versions[source_id]) for source_id in batch]
                    ),
                )
                .order_by(chunks.c.source_id, chunks.c.chunk_no)
            ).all()
            for row in rows:
                found.setdefault(row.source_id, []).append(
                    tuple(unpack_vector(row.vector, row.dims))
                )
        return found

    def nearest_chunks(
        self,
        principal_id: str,
        queries: Mapping[str, Sequence[Sequence[float]]],
        *,
        model: str,
        kind: SemanticSourceKind,
        source_id: str,
    ) -> dict[str, list[ChunkScore]]:
        """Every chunk of one source, scored per query set, in one read (WP-SUS-2).

        The standup signal pass's transcript read: the chunks of one transcript under
        `model` are read once and, for each named set of query vectors (an item's own
        vectors), each chunk scores its best cosine to any of them. Each set's answer
        is best first (ties by chunk number), with locator and text digest; the
        caller narrows it (a speaker's span) and shows the nearest to the judge.
        """
        prepared = _queries(queries)
        if not prepared:
            return {}
        statement = principal_scoped(
            select(
                chunks.c.chunk_no,
                chunks.c.dims,
                chunks.c.vector,
                chunks.c.locator,
                chunks.c.text_digest,
            ),
            chunks,
            capture_context(principal_id),
        ).where(
            chunks.c.source_kind == kind.value,
            chunks.c.source_id == source_id,
            chunks.c.model == model,
        )
        mul = operator.mul
        scored: dict[str, list[ChunkScore]] = {key: [] for key in prepared}
        for row in self._connection.execute(statement):
            stored = unpack_vector(row.vector, row.dims)
            for key, vectors in prepared.items():
                best = max(
                    (sum(map(mul, query, stored)) for query in vectors if len(query) == row.dims),
                    default=None,
                )
                if best is not None:
                    scored[key].append(
                        ChunkScore(
                            chunk_no=row.chunk_no,
                            score=best,
                            locator=row.locator,
                            text_digest=row.text_digest,
                        )
                    )
        return {
            key: sorted(found, key=lambda chunk: (-chunk.score, chunk.chunk_no))
            for key, found in scored.items()
        }

    def nearest_among(
        self,
        principal_id: str,
        queries: Mapping[str, Sequence[Sequence[float]]],
        *,
        model: str,
        kind: SemanticSourceKind,
        source_ids: Sequence[str],
        include_derived: bool = False,
    ) -> dict[str, list[SourceScore]]:
        """Each named source's best score per query set, in one read (WP-SUS-2).

        `nearest_sources` for sources the caller has already chosen by identifier
        (the mail linked to a standup's Projects), not by Project: the chunks are
        read once (per 500 sources) and scored against every named set of query
        vectors. The same dims and derived prefilters. Each set's answer is best
        first, ties by source id.
        """
        prepared = _queries(queries)
        if not prepared or not source_ids:
            return {}
        mul = operator.mul
        best: dict[str, dict[str, float]] = {key: {} for key in prepared}
        for batch in _batches(list(dict.fromkeys(source_ids))):
            statement = principal_scoped(
                select(chunks.c.source_id, chunks.c.dims, chunks.c.vector),
                chunks,
                capture_context(principal_id),
            ).where(
                chunks.c.source_kind == kind.value,
                chunks.c.model == model,
                chunks.c.source_id.in_(list(batch)),
            )
            if not include_derived:
                statement = statement.where(chunks.c.derived == false())
            for row in self._connection.execute(statement):
                stored = unpack_vector(row.vector, row.dims)
                for key, vectors in prepared.items():
                    for query in vectors:
                        if len(query) != row.dims:
                            continue
                        score = sum(map(mul, query, stored))
                        if score > best[key].get(row.source_id, -math.inf):
                            best[key][row.source_id] = score
        return {
            key: [
                SourceScore(source_kind=kind.value, source_id=source_id, score=score)
                for source_id, score in sorted(found.items(), key=lambda item: (-item[1], item[0]))
            ]
            for key, found in best.items()
        }

    def nearest_each(
        self,
        principal_id: str,
        queries: Mapping[str, Sequence[Sequence[float]]],
        *,
        model: str,
        source_kinds: Sequence[SemanticSourceKind],
        from_utc: datetime,
        to_utc: datetime,
    ) -> dict[str, NearestHit]:
        """The one chunk nearest each named query set, in `[from_utc, to_utc)` (WP-SUS-2).

        `nearest(..., limit=1)` for many query sets over one bounded read: the chunks
        of `source_kinds` under `model` whose item time is in the window are read once
        and scored against every set; each set keeps its best chunk (ties by kind,
        source and chunk). Derived text is excluded. A set with no chunk is absent.
        """
        prepared = _queries(queries)
        if not prepared or not source_kinds:
            return {}
        statement = principal_scoped(
            select(
                chunks.c.source_kind,
                chunks.c.source_id,
                chunks.c.chunk_no,
                chunks.c.dims,
                chunks.c.vector,
            ),
            chunks,
            capture_context(principal_id),
        ).where(
            chunks.c.source_kind.in_([kind.value for kind in source_kinds]),
            chunks.c.model == model,
            chunks.c.derived == false(),
            chunks.c.item_time >= from_utc,
            chunks.c.item_time < to_utc,
        )
        mul = operator.mul
        best: dict[str, _Scored] = {}
        for row in self._connection.execute(statement):
            stored = unpack_vector(row.vector, row.dims)
            for key, vectors in prepared.items():
                score = max(
                    (sum(map(mul, query, stored)) for query in vectors if len(query) == row.dims),
                    default=None,
                )
                if score is None:
                    continue
                candidate = _Scored(-score, row.source_kind, row.source_id, row.chunk_no)
                held = best.get(key)
                if held is None or candidate < held:
                    best[key] = candidate
        if not best:
            return {}
        details = self._chunk_details(principal_id, model, list(dict.fromkeys(best.values())))
        answer: dict[str, NearestHit] = {}
        for key, pick in best.items():
            detail = details.get((pick.source_kind, pick.source_id, pick.chunk_no))
            if detail is None:
                continue
            row = detail
            answer[key] = NearestHit(
                source_kind=pick.source_kind,
                source_id=pick.source_id,
                source_version=row.source_version,
                chunk_no=pick.chunk_no,
                score=-pick.negative_score,
                item_time=row.item_time,
                project_id=row.project_id,
                locator=row.locator,
                text_digest=row.text_digest,
                derived=row.derived,
            )
        return answer

    def _chunk_details(
        self, principal_id: str, model: str, picks: Sequence[_Scored]
    ) -> dict[tuple[str, str, int], Row[Any]]:
        """The non-vector columns of the chosen chunks, read back by key."""
        keys = [(pick.source_kind, pick.source_id, pick.chunk_no) for pick in picks]
        statement = principal_scoped(
            select(
                chunks.c.source_kind,
                chunks.c.source_id,
                chunks.c.chunk_no,
                chunks.c.source_version,
                chunks.c.item_time,
                chunks.c.project_id,
                chunks.c.locator,
                chunks.c.text_digest,
                chunks.c.derived,
            ),
            chunks,
            capture_context(principal_id),
        ).where(
            chunks.c.model == model,
            tuple_(chunks.c.source_kind, chunks.c.source_id, chunks.c.chunk_no).in_(keys),
        )
        return {
            (row.source_kind, row.source_id, row.chunk_no): row
            for row in self._connection.execute(statement)
        }


class _Scored(NamedTuple):
    """A chunk's negated score and coordinates: tuple order is the ranking order."""

    negative_score: float
    source_kind: str
    source_id: str
    chunk_no: int


def _not_withheld_remote(principal_id: str) -> ColumnElement[bool]:
    """A chunk that is not a Knowledge Assertion withheld from remote callers."""
    assertion = cast(Table, knowledge_assertions.alias("withheld_assertion"))
    withheld = (
        select(literal(1))
        .select_from(assertion)
        .where(
            matching_partition_criterion(assertion, chunks),
            assertion.c.assertion_id == chunks.c.source_id,
            assertion_withheld_remote(assertion, principal_id),
        )
        .exists()
    )
    return or_(chunks.c.source_kind != SemanticSourceKind.KNOWLEDGE_ASSERTION.value, ~withheld)


def _linked_to(entity_ids: Sequence[str], roles: Sequence[str]) -> ColumnElement[bool]:
    """WP-ELR-2a: a chunk whose source is linked, in its own Principal's partition, to
    any of `entity_ids` under one of `roles` (no entity or no role: nothing matches)."""
    if not entity_ids or not roles:
        return false()
    link = cast(Table, source_entity_links.alias("filter_link"))
    return (
        select(literal(1))
        .select_from(link)
        .where(
            matching_partition_criterion(link, chunks),
            link.c.source_kind == chunks.c.source_kind,
            link.c.source_id == chunks.c.source_id,
            link.c.entity_id.in_(list(entity_ids)),
            link.c.role.in_(list(roles)),
        )
        .exists()
    )


def _mail_linked_to(project_ids: Sequence[str]) -> ColumnElement[bool]:
    """WP-MPL: a mail chunk whose message the Project filter finds under one of `project_ids`.

    The rule is `domain.search.mail_project_links.filter_projects` (pinned to this by
    a database test): the Project must be among the message's strongest
    deterministic tier's Projects (all of them when several share it, which is why
    the filter reads the link table rather than the chunk's own column), and when
    that is the participant tier, it may name at most
    `FILTER_MAX_PARTICIPANT_PROJECTS`. A weaker tier never admits a message, and a
    suggested tier never counts.
    """
    link = cast(Table, communication_project_links.alias("filter_project_link"))
    best = cast(Table, communication_project_links.alias("filter_project_best"))
    peer = cast(Table, communication_project_links.alias("filter_project_peer"))
    best_tier = (
        select(func.min(best.c.tier))
        .where(
            # Correlated to the enclosing link row, as in `message_chunk_project`.
            matching_partition_criterion(best, link),
            best.c.message_id == link.c.message_id,
            best.c.tier <= DETERMINISTIC_MAX_TIER,
        )
        .scalar_subquery()
    )
    participant_projects = (
        select(func.count(distinct(peer.c.project_id)))
        .where(
            matching_partition_criterion(peer, link),
            peer.c.message_id == link.c.message_id,
            peer.c.tier == PARTICIPANT_TIER,
        )
        .scalar_subquery()
    )
    linked = (
        select(literal(1))
        .select_from(link)
        .where(
            matching_partition_criterion(link, chunks),
            link.c.message_id == chunks.c.source_id,
            link.c.project_id.in_(list(project_ids)),
            link.c.tier <= DETERMINISTIC_MAX_TIER,
            link.c.tier == best_tier,
            or_(
                link.c.tier != PARTICIPANT_TIER,
                participant_projects <= FILTER_MAX_PARTICIPANT_PROJECTS,
            ),
        )
        .exists()
    )
    return and_(chunks.c.source_kind == SemanticSourceKind.COMMUNICATION_MESSAGE.value, linked)


def _best_per_source(scored: Iterable[_Scored]) -> list[_Scored]:
    """Each source's best-scoring chunk (ties: the lowest chunk number)."""
    best: dict[tuple[str, str], _Scored] = {}
    for item in scored:
        key = (item.source_kind, item.source_id)
        held = best.get(key)
        if held is None or item < held:
            best[key] = item
    return list(best.values())


def _queries(
    queries: Mapping[str, Sequence[Sequence[float]]],
) -> dict[str, list[array[float]]]:
    """Each named query set as float32 arrays (empty vectors and empty sets dropped)."""
    prepared = {
        key: [unpack_vector(pack_vector(vector), len(vector)) for vector in vectors if vector]
        for key, vectors in queries.items()
    }
    return {key: vectors for key, vectors in prepared.items() if vectors}

"""WP-PDI-3: `ProjectDocumentReadRepository` over the PDI catalog (PDI-PLAT-12-14, 17).

Extends `SqlProjectDocumentStore` (the internal status and passage reads of
WP-PDI-1/2) on one transaction's connection. Every statement is partitioned by
the Principal and the project (`_mine` / `matching_partition_criterion`), and
every current read re-applies a query-time guard beside the projection it
reads: the active INDEX head's admission, `current` presence and no producer or
operator withholding. The passage reads compose the store's own guarded
selects (`_current_passage_select`, `_historical_passage_select`).

Full text is PostgreSQL `simple`: the metadata projection's generated, GIN
indexed `search_document` (name weight A, path B, advisory metadata C), and for
passages the stored generated `search_vector` and its GIN index
`project_document_content_passages_search_vector` (WP-PDI-13, revision
`3f8a6d2c9e17`; the same expression as the WP-PDI-3 expression index
`project_document_content_passages_search` of `f7c3a9d1e2b4`). A passage search
finds its matches through that index first (`_matched_passages`), then applies
the guards.
The query terms are bound parameters of `plainto_tsquery` / `phraseto_tsquery`
only; source text is never interpreted.
"""

from __future__ import annotations

import hashlib
import heapq
import operator
import typing
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Final

from sqlalchemy import (
    TIMESTAMP,
    BigInteger,
    ColumnElement,
    Select,
    Table,
    Text,
    and_,
    case,
    cast,
    exists,
    false,
    func,
    literal,
    literal_column,
    not_,
    or_,
    select,
    true,
    tuple_,
    values,
)
from sqlalchemy import column as sql_column
from sqlalchemy.dialects.postgresql import aggregate_order_by as _aggregate_order_by
from sqlalchemy.engine import Connection, Row

from my_pa.contracts.ports import ProjectDocumentReadRepository
from my_pa.domain.project_documents.association import AssociationRecord
from my_pa.domain.project_documents.catalog import AdmissionRecord, PassageEvidence
from my_pa.domain.project_documents.content import ObjectStatus
from my_pa.domain.project_documents.contract import LIVE, PublicationKind
from my_pa.domain.project_documents.extraction import NO_EXTRACTOR
from my_pa.domain.project_documents.health import (
    EXTRACTION_BLOCKING_REASONS,
    ConsumerHealth,
    JobQueueHealth,
    WriterHealth,
)
from my_pa.domain.project_documents.inventory import ChangeKind, Presence
from my_pa.domain.project_documents.reads import (
    OBSERVED_INSTANT_NAIVE,
    OBSERVED_INSTANT_ZONED,
    HistoryRow,
    ItemFilters,
    ItemHit,
    ItemRecord,
    LibraryCoverage,
    ObservedItem,
    ParsedQuery,
    PassageHit,
    QueryGroup,
    VariantRow,
    parse_bound,
)
from my_pa.domain.project_documents.semantic import (
    SemanticCoverage,
    SemanticPassage,
    SemanticState,
)
from my_pa.domain.search.semantic_sources import SemanticSourceKind
from my_pa.infrastructure.persistence.embedding_chunks import pack_vector, unpack_vector
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    matching_partition_criterion,
    partition_criterion,
)
from my_pa.infrastructure.persistence.project_document_associations import (
    live_association_heads,
)
from my_pa.infrastructure.persistence.project_document_semantic import (
    chunk_of_passage,
    semantic_coverage,
    semantic_state,
)
from my_pa.infrastructure.persistence.project_documents import (
    WITHHOLD_PRESENCE,
    SqlProjectDocumentStore,
    _admission,
    _historical_evidence,
    _passage_evidence,
    admissions,
    content_current,
    content_objects,
    content_withheld,
    current,
    heads,
    items,
    observations,
    passages,
    states,
)
from my_pa.infrastructure.persistence.tables import (
    PROJECT_DOCUMENT_FAMILY_LEAD_KEY,
    PROJECT_DOCUMENT_FOLDER_KEY,
    embedding_chunks,
    project_document_classification_jobs,
    project_document_content_writer_items,
    project_document_content_writer_states,
    project_document_extraction_jobs,
    project_document_family_members,
    project_document_mirror_bindings,
    project_document_relation_states,
    project_document_relations,
    project_document_semantic_states,
)

__all__ = ["SqlProjectDocumentReads"]

#: `aggregate_order_by`, typed: untyped at the declared SQLAlchemy floor.
aggregate_order_by = typing.cast("Callable[..., ColumnElement[Any]]", _aggregate_order_by)

_SIMPLE: Final[ColumnElement[Any]] = literal_column("'simple'::regconfig")
#: Restates the passage GIN expression index exactly (constants, never parameters).
_SPLIT_FROM: Final[ColumnElement[Any]] = literal_column("'./_-'")
_SPLIT_TO: Final[ColumnElement[Any]] = literal_column("'    '")
_SCORE_SCALE: Final = 1_000_000
#: An exact item id, eTag or whole-name match ranks above any text score.
_EXACT_BOOST: Final = 1_000_000_000


def _passage_vector() -> ColumnElement[Any]:
    """The passage's stored lexical vector (WP-PDI-13, `3f8a6d2c9e17`).

    Generated from `text` by exactly the WP-PDI-3 expression
    (`to_tsvector('simple', translate(text, './_-', '    '))`) and GIN indexed,
    so neither a filter nor a rank parses a passage's text at query time.
    """
    return passages.c.search_vector


def _matched_passages(principal_id: str, project_id: str, query: ParsedQuery) -> Any:  # noqa: ANN401 - a SQLAlchemy CTE
    """The project's passages matching `query`, with their rank score (WP-PDI-13).

    A `MATERIALIZED` CTE over the passages table alone, so PostgreSQL computes it
    once, before any guard join, through the GIN index on the stored vector
    (`project_document_content_passages_search_vector`), and ranks only the
    matches' stored vectors. The guarded select then keeps the matches that are
    current (or historical) evidence. Without this, the planner could drive
    the guard joins first and test (and rank) every passage of the project.
    """
    vector = _passage_vector()
    return (
        select(
            passages.c.principal_id,
            passages.c.project_id,
            passages.c.version_key,
            passages.c.ordinal,
            _score(vector, query).label("score"),
        )
        .where(
            partition_criterion(passages, capture_context(principal_id)),
            passages.c.project_id == project_id,
            vector.op("@@")(_filter_query(query)),
        )
        .cte("pdi_matched_passages")
        .prefix_with("MATERIALIZED")
    )


def _form_query(form: Sequence[str]) -> ColumnElement[Any]:
    if len(form) > 1:
        return func.phraseto_tsquery(_SIMPLE, " ".join(form))
    return func.plainto_tsquery(_SIMPLE, form[0])


def _forms_query(forms: Sequence[Sequence[str]]) -> ColumnElement[Any]:
    """Any of `forms` (OR)."""
    expression: ColumnElement[Any] = _form_query(forms[0])
    for form in forms[1:]:
        expression = expression.op("||")(_form_query(form))
    return expression


def _group_query(group: QueryGroup) -> ColumnElement[Any]:
    """One group: its own form OR each alternate (WP-PDI-16: lexicon phrases too).

    Alternatives are OR'd inside the group only; groups are combined by the
    caller (AND for the filter), so expansion never widens a query past its
    groups. A merged group (`QueryGroup.parts`, cc1 F11) also matches the AND
    of its parts, the unexpanded query's own conjuncts.
    """
    expression = _forms_query(group.forms)
    if group.parts:
        together = _forms_query(group.parts[0])
        for part in group.parts[1:]:
            together = together.op("&&")(_forms_query(part))
        expression = together.op("||")(expression)
    return expression


def _combine(groups: Sequence[QueryGroup], operator: str) -> ColumnElement[Any]:
    expression = _group_query(groups[0])
    for group in groups[1:]:
        expression = expression.op(operator)(_group_query(group))
    return expression


def _filter_query(query: ParsedQuery) -> ColumnElement[Any]:
    return _combine(query.required, "&&")


def _rank_query(query: ParsedQuery) -> ColumnElement[Any]:
    return _combine(query.groups, "||")


def _score(vector: ColumnElement[Any], query: ParsedQuery) -> ColumnElement[Any]:
    return cast(func.round(func.ts_rank_cd(vector, _rank_query(query)) * _SCORE_SCALE), BigInteger)


def _int(value: object) -> int | None:
    return value if isinstance(value, int) else None


def _instant_of(column: ColumnElement[Any]) -> ColumnElement[Any]:
    """A stored text instant as `timestamptz` (UTC when zoneless), else NULL.

    The two patterns are the domain's (`OBSERVED_INSTANT_*`), so SQL and the
    Python `parse_observed_instant` agree on what is an instant; a value that is
    not one is NULL and never satisfies a bounded filter.
    """
    return case(
        (column.regexp_match(OBSERVED_INSTANT_ZONED), cast(column, TIMESTAMP(timezone=True))),
        (
            column.regexp_match(OBSERVED_INSTANT_NAIVE),
            func.timezone(literal_column("'UTC'"), cast(column, TIMESTAMP(timezone=False))),
        ),
        else_=None,
    )


def _modified_between(
    column: ColumnElement[Any], modified_from: str | None, modified_to: str | None
) -> list[ColumnElement[bool]]:
    """Bounded `last_modified_utc` filters, compared as instants (never as text)."""
    conditions: list[ColumnElement[bool]] = []
    instant = _instant_of(column)
    if modified_from is not None:
        conditions.append(instant >= parse_bound(modified_from, end=False))
    if modified_to is not None:
        conditions.append(instant <= parse_bound(modified_to, end=True))
    return conditions


def _field_vectors() -> tuple[ColumnElement[Any], ...]:
    """The metadata projection's fields as separate vectors (see `_phrase_within_a_field`)."""
    return (
        func.to_tsvector(_SIMPLE, func.translate(current.c.item_name, _SPLIT_FROM, _SPLIT_TO)),
        func.to_tsvector(_SIMPLE, func.translate(current.c.tree_path, _SPLIT_FROM, _SPLIT_TO)),
        func.to_tsvector(_SIMPLE, func.coalesce(current.c.doc_type, "")),
        func.to_tsvector(_SIMPLE, func.coalesce(current.c.vendor, "")),
        func.to_tsvector(_SIMPLE, func.coalesce(current.c.keywords, "")),
    )


def _phrase_within_a_field(query: ParsedQuery) -> list[ColumnElement[bool]]:
    """Each required phrase must match inside one field.

    `search_document` concatenates the field vectors, which makes the last word
    of the name adjacent to the first word of the path; the indexed match stays
    the prefilter and this re-check refuses a phrase spanning that boundary.
    """
    conditions: list[ColumnElement[bool]] = []
    for group in query.required:
        if group.parts:
            # A merged group: its forms within one field, or each part (a
            # phrase part within one field) as the unexpanded query had it.
            forms = _forms_query(group.forms)
            each = [
                or_(*(vector.op("@@")(_forms_query(part)) for vector in _field_vectors()))
                for part in group.parts
                if any(len(form) > 1 for form in part)
            ]
            conditions.append(
                or_(
                    *(vector.op("@@")(forms) for vector in _field_vectors()),
                    and_(true(), *each),
                )
            )
        elif len(group.tokens) > 1:
            phrase = _group_query(group)
            conditions.append(or_(*(vector.op("@@")(phrase) for vector in _field_vectors())))
    return conditions


def _gaps(value: object) -> tuple[str, ...]:
    return tuple(str(gap) for gap in value) if isinstance(value, list) else ()


def _superseded(table: Any) -> Any:  # noqa: ANN401
    """A `none` job of bytes another extractor has a job for (WP-PDI-25).

    Switching the extended formats on re-queues a file under its new route and
    leaves the old `none` row: health counts the file once, by the new job.
    """
    other: Any = table.alias("newer")
    return and_(
        table.c.extractor_id == NO_EXTRACTOR.extractor_id,
        exists().where(
            matching_partition_criterion(other, table),
            other.c.project_id == table.c.project_id,
            other.c.sha256 == table.c.sha256,
            other.c.extractor_id != NO_EXTRACTOR.extractor_id,
        ),
    )


class SqlProjectDocumentReads(SqlProjectDocumentStore, ProjectDocumentReadRepository):
    """The eight reads' catalog queries on one transaction's connection."""

    def __init__(self, connection: Connection) -> None:
        super().__init__(connection)

    # --- guards -----------------------------------------------------------------

    def _withheld_item(self, table: Any) -> ColumnElement[bool]:  # noqa: ANN401
        """Correlated: `table`'s (drive, item) is withheld by presence or withholding."""
        # `correlate_except(items)`: the enclosing select may itself join `items`
        # (the historical passage select does), and SQLAlchemy would otherwise
        # auto-correlate this subquery's FROM away.
        sticky = (
            select(items.c.item_id)
            .where(
                matching_partition_criterion(items, table),
                items.c.project_id == table.c.project_id,
                items.c.drive_id == table.c.drive_id,
                items.c.item_id == table.c.item_id,
                items.c.presence.in_(sorted(WITHHOLD_PRESENCE)),
            )
            .correlate_except(items)
            .exists()
        )
        return or_(sticky, self._withheld(table))

    def _current_guard(self, principal_id: str, project_id: str) -> list[ColumnElement[bool]]:
        """Query-time guard of the metadata projection, independent of its rebuild."""
        head = (
            select(heads.c.active_admission_id)
            .where(
                self._mine(heads, principal_id, project_id),
                heads.c.kind == PublicationKind.INDEX.value,
            )
            .scalar_subquery()
        )
        live = (
            select(items.c.item_id)
            .where(
                matching_partition_criterion(items, current),
                items.c.project_id == current.c.project_id,
                items.c.drive_id == current.c.drive_id,
                items.c.item_id == current.c.item_id,
                items.c.presence == Presence.CURRENT.value,
            )
            .exists()
        )
        return [
            self._mine(current, principal_id, project_id),
            current.c.index_admission_id == head,
            live,
            ~self._withheld(current),
        ]

    # --- admissions -------------------------------------------------------------

    def admission_of_publication(
        self, principal_id: str, project_id: str, kind: PublicationKind, publication_id: str
    ) -> AdmissionRecord | None:
        row = self._connection.execute(
            select(admissions).where(
                self._mine(admissions, principal_id, project_id),
                admissions.c.kind == kind.value,
                admissions.c.publication_id == publication_id,
            )
        ).first()
        return None if row is None else _admission(row)

    def previous_admission_id(
        self, principal_id: str, project_id: str, kind: PublicationKind
    ) -> str | None:
        value = self._connection.execute(
            select(heads.c.previous_admission_id).where(
                self._mine(heads, principal_id, project_id), heads.c.kind == kind.value
            )
        ).scalar_one_or_none()
        return value if isinstance(value, str) else None

    # --- metadata search --------------------------------------------------------

    def _selected_coverage(self, principal_id: str, project_id: str) -> ColumnElement[Any]:
        if not self._content_enabled(principal_id, project_id):
            return literal_column("NULL")
        cc = content_current
        return (
            select(cc.c.coverage)
            .where(
                matching_partition_criterion(cc, current),
                cc.c.project_id == current.c.project_id,
                cc.c.drive_id == current.c.drive_id,
                cc.c.item_id == current.c.item_id,
                cc.c.source_etag == current.c.source_etag,
                cc.c.selected.is_(True),
            )
            .limit(1)
            .scalar_subquery()
        )

    def _item_select(self, principal_id: str, project_id: str) -> Select[Any]:
        return select(
            current.c.drive_id,
            current.c.item_id,
            current.c.library_side,
            current.c.item_name,
            current.c.tree_path,
            current.c.web_url,
            current.c.source_etag,
            current.c.size_bytes,
            current.c.last_modified_utc,
            current.c.index_publication_id,
            current.c.enrichment_publication_id,
            current.c.enrichment_join,
            current.c.doc_type,
            current.c.csi_division,
            current.c.vendor,
            current.c.keywords,
            current.c.summary,
            current.c.confidence,
            current.c.classification_method,
            current.c.enrichment_status,
            current.c.enriched_utc,
            current.c.enrichment_version,
            self._selected_coverage(principal_id, project_id).label("content_coverage"),
        ).where(*self._current_guard(principal_id, project_id))

    @staticmethod
    def _item_hit(row: Row[Any], *, score: int = 0, exact: bool = False) -> ItemHit:
        return ItemHit(
            score=score,
            exact=exact,
            drive_id=row.drive_id,
            item_id=row.item_id,
            library_side=row.library_side,
            item_name=row.item_name,
            tree_path=row.tree_path,
            web_url=row.web_url,
            source_etag=row.source_etag,
            size_bytes=row.size_bytes,
            last_modified_utc=row.last_modified_utc,
            index_publication_id=row.index_publication_id,
            enrichment_publication_id=row.enrichment_publication_id,
            enrichment_join=row.enrichment_join,
            doc_type=row.doc_type,
            csi_division=row.csi_division,
            vendor=row.vendor,
            keywords=row.keywords,
            summary=row.summary,
            confidence=row.confidence,
            classification_method=row.classification_method,
            enrichment_status=row.enrichment_status,
            enriched_utc=row.enriched_utc,
            enrichment_version=row.enrichment_version,
            content_coverage=row.content_coverage,
        )

    @staticmethod
    def _filters(filters: ItemFilters) -> list[ColumnElement[bool]]:
        conditions: list[ColumnElement[bool]] = []
        if filters.drive_id is not None:
            conditions.append(current.c.drive_id == filters.drive_id)
        if filters.library is not None:
            conditions.append(func.lower(current.c.library_side) == filters.library.lower())
        for column, value in (
            (current.c.doc_type, filters.doc_type),
            (current.c.vendor, filters.vendor),
            (current.c.csi_division, filters.csi_division),
        ):
            if value is not None:
                conditions.append(func.lower(column) == value.lower())
        if filters.extension is not None:
            conditions.append(
                func.lower(current.c.item_name).like("%." + filters.extension, escape="\\")
            )
        if filters.enrichment == "enriched":
            conditions.append(current.c.enrichment_join.is_not(None))
        elif filters.enrichment == "unenriched":
            conditions.append(current.c.enrichment_join.is_(None))
        conditions.extend(
            _modified_between(
                current.c.last_modified_utc, filters.modified_from, filters.modified_to
            )
        )
        return conditions

    def ranked_items(
        self,
        principal_id: str,
        project_id: str,
        *,
        query: ParsedQuery,
        filters: ItemFilters,
        after: tuple[int, str, str] | None,
        limit: int,
    ) -> list[ItemHit]:
        exact = or_(
            current.c.item_id == query.exact,
            current.c.source_etag == query.exact,
            func.lower(current.c.item_name) == query.exact.lower(),
        )
        matched = current.c.search_document.op("@@")(_filter_query(query))
        score = _score(current.c.search_document, query) + case((exact, _EXACT_BOOST), else_=0)
        inner = (
            self._item_select(principal_id, project_id)
            .add_columns(score.label("score"), exact.label("exact"))
            .where(
                or_(and_(matched, *_phrase_within_a_field(query)), exact),
                *self._filters(filters),
            )
            .subquery()
        )
        conditions: list[ColumnElement[bool]] = []
        if after is not None:
            position_score, position_drive, position_item = after
            conditions.append(
                or_(
                    inner.c.score < position_score,
                    and_(
                        inner.c.score == position_score,
                        tuple_(inner.c.drive_id, inner.c.item_id)
                        > tuple_(literal(position_drive), literal(position_item)),
                    ),
                )
            )
        statement = (
            select(inner)
            .where(*conditions)
            .order_by(inner.c.score.desc(), inner.c.drive_id, inner.c.item_id)
            .limit(limit)
        )
        return [
            self._item_hit(row, score=int(row.score), exact=bool(row.exact))
            for row in self._connection.execute(statement)
        ]

    def current_item(
        self, principal_id: str, project_id: str, drive_id: str, item_id: str
    ) -> ItemHit | None:
        row = self._connection.execute(
            self._item_select(principal_id, project_id).where(
                current.c.drive_id == drive_id, current.c.item_id == item_id
            )
        ).first()
        return None if row is None else self._item_hit(row)

    # --- WP-PDI-14: the association policy's inputs ----------------------------------

    def association_heads(
        self,
        principal_id: str,
        project_id: str,
        keys: Sequence[tuple[str, str]] | None,
    ) -> list[AssociationRecord]:
        return live_association_heads(self._connection, principal_id, project_id, keys)

    def item_paths(
        self, principal_id: str, project_id: str, keys: Sequence[tuple[str, str]]
    ) -> dict[tuple[str, str], str]:
        listed = sorted(set(keys))
        found: dict[tuple[str, str], str] = {}
        for start in range(0, len(listed), 500):
            batch = listed[start : start + 500]
            statement = select(current.c.drive_id, current.c.item_id, current.c.tree_path).where(
                *self._current_guard(principal_id, project_id),
                tuple_(current.c.drive_id, current.c.item_id).in_(
                    [tuple_(literal(d), literal(i)) for d, i in batch]
                ),
            )
            for row in self._connection.execute(statement):
                found[(row.drive_id, row.item_id)] = row.tree_path
        return found

    def current_item_versions(
        self,
        principal_id: str,
        project_id: str,
        keys: Sequence[tuple[str, str]] | None = None,
    ) -> list[tuple[str, str, str, str]]:
        if keys is not None and not keys:
            return []
        found: list[tuple[str, str, str, str]] = []
        listed = [None] if keys is None else sorted(set(keys))
        for start in range(0, len(listed), 500):
            statement = select(
                current.c.drive_id, current.c.item_id, current.c.source_etag, current.c.tree_path
            ).where(*self._current_guard(principal_id, project_id))
            if keys is not None:
                batch = [key for key in listed[start : start + 500] if key is not None]
                statement = statement.where(
                    tuple_(current.c.drive_id, current.c.item_id).in_(
                        [tuple_(literal(d), literal(i)) for d, i in batch]
                    )
                )
            found.extend(
                (row.drive_id, row.item_id, row.source_etag, row.tree_path)
                for row in self._connection.execute(
                    statement.order_by(current.c.drive_id, current.c.item_id)
                )
            )
        return found

    def current_item_count(self, principal_id: str, project_id: str) -> int:
        """WP-PDI-16 (N6): how many current items the guard serves (one count)."""
        return int(
            self._connection.execute(
                select(func.count())
                .select_from(current)
                .where(*self._current_guard(principal_id, project_id))
            ).scalar_one()
        )

    def version_paths(
        self, principal_id: str, project_id: str, refs: Sequence[tuple[str, str, str]]
    ) -> dict[tuple[str, str, str], str]:
        """WP-PDI-16 (N3): each version's own tree path (its newest observation)."""
        listed = sorted(set(refs))
        found: dict[tuple[str, str, str], str] = {}
        o, a = observations, admissions
        for start in range(0, len(listed), 500):
            batch = listed[start : start + 500]
            statement = (
                select(o.c.drive_id, o.c.item_id, o.c.source_etag, o.c.tree_path)
                .select_from(
                    o.join(
                        a,
                        and_(
                            matching_partition_criterion(o, a),
                            a.c.project_id == o.c.project_id,
                            a.c.admission_id == o.c.admission_id,
                        ),
                    )
                )
                .where(
                    self._mine(o, principal_id, project_id),
                    tuple_(o.c.drive_id, o.c.item_id, o.c.source_etag).in_(
                        [tuple_(literal(d), literal(i), literal(e)) for d, i, e in batch]
                    ),
                )
                .order_by(
                    o.c.drive_id,
                    o.c.item_id,
                    o.c.source_etag,
                    a.c.source_observed_utc.desc(),
                    a.c.admission_id.desc(),
                )
                .distinct(o.c.drive_id, o.c.item_id, o.c.source_etag)
            )
            for row in self._connection.execute(statement):
                found[(row.drive_id, row.item_id, row.source_etag)] = row.tree_path
        return found

    def opening_texts(
        self, principal_id: str, project_id: str, version_keys: Sequence[str], chars: int
    ) -> dict[str, str]:
        """WP-PDI-16 cc1 (F7): each version's first passage (lowest ordinal), its
        first `chars` characters: the document's opening, whichever passage a
        query found."""
        listed = sorted(set(version_keys))
        found: dict[str, str] = {}
        for start in range(0, len(listed), 500):
            batch = listed[start : start + 500]
            statement = (
                select(passages.c.version_key, func.left(passages.c.text, chars).label("text"))
                .where(
                    self._mine(passages, principal_id, project_id),
                    passages.c.version_key.in_(batch),
                )
                .order_by(passages.c.version_key, passages.c.ordinal)
                .distinct(passages.c.version_key)
            )
            for row in self._connection.execute(statement):
                found[row.version_key] = row.text
        return found

    def folder_siblings(
        self,
        principal_id: str,
        project_id: str,
        families: Sequence[tuple[str, str, str]],
        limit: int,
        after: Mapping[tuple[str, str], str] | None = None,
    ) -> list[tuple[str, str, str, str, str]]:
        """WP-PDI-16: guarded current files of `(drive, folder, family lead)` keys.

        The files directly in each folder whose name carries one of the folder's
        leads (`revisions.family_lead`): a superset of the wanted revision
        families, read through `project_document_current_by_family` (cc2 RR-1),
        so the cost follows the families, not the folder or the project. At most
        `limit` rows *per folder*, in item order after `after[(drive, folder)]`
        (a caller pages a folder that filled its `limit`):
        `(drive, item, eTag, name, tree path)`. For revision families only.
        """
        keys = sorted(set(families))
        if not keys or limit < 1:
            return []
        start = after or {}
        head = (
            select(heads.c.active_admission_id)
            .where(
                self._mine(heads, principal_id, project_id),
                heads.c.kind == PublicationKind.INDEX.value,
            )
            .scalar_subquery()
        )
        wanted = (
            values(
                sql_column("drive_id", Text),
                sql_column("folder", Text),
                sql_column("lead", Text),
                sql_column("after", Text),
                name="pdi_family_keys",
            )
            .data(
                [
                    (drive, folder, lead, start.get((drive, folder), ""))
                    for drive, folder, lead in keys
                ]
            )
            .alias("pdi_family_keys")
        )
        # The index holds digests (cc3 C2-2). A digest collision could only add
        # rows: the caller recomputes each row's folder and family from its path
        # and name (`revisions.family_key`), so no value recheck is needed.
        folder_key: ColumnElement[str] = literal_column(PROJECT_DOCUMENT_FOLDER_KEY, Text)
        lead_key: ColumnElement[str] = literal_column(PROJECT_DOCUMENT_FAMILY_LEAD_KEY, Text)
        # The keys' current rows first (one index seek per key, materialized),
        # then the guard (`_current_guard`'s live and withheld checks) on those
        # rows only: the guard's correlated checks never multiply over the project.
        listed_rows = (
            select(current, wanted.c.folder)
            .select_from(
                current.join(
                    wanted,
                    and_(
                        current.c.drive_id == wanted.c.drive_id,
                        folder_key == func.md5(wanted.c.folder),
                        lead_key == func.md5(wanted.c.lead),
                        current.c.item_id > wanted.c.after,
                    ),
                )
            )
            .where(
                self._mine(current, principal_id, project_id),
                current.c.index_admission_id == head,
            )
            .cte("pdi_folder_rows")
            .prefix_with("MATERIALIZED")
        )
        rows = typing.cast(Table, listed_rows)
        live = (
            select(items.c.item_id)
            .where(
                matching_partition_criterion(items, rows),
                items.c.project_id == rows.c.project_id,
                items.c.drive_id == rows.c.drive_id,
                items.c.item_id == rows.c.item_id,
                items.c.presence == Presence.CURRENT.value,
            )
            .exists()
        )
        numbered = (
            select(
                rows.c.drive_id,
                rows.c.item_id,
                rows.c.source_etag,
                rows.c.item_name,
                rows.c.tree_path,
                func.row_number()
                .over(partition_by=(rows.c.drive_id, rows.c.folder), order_by=rows.c.item_id)
                .label("position"),
            )
            .where(live, ~self._withheld(rows))
            .subquery()
        )
        statement = (
            select(numbered)
            .where(numbered.c.position <= limit)
            .order_by(numbered.c.drive_id, numbered.c.item_id)
        )
        return [
            (row.drive_id, row.item_id, row.source_etag, row.item_name, row.tree_path)
            for row in self._connection.execute(statement)
        ]

    # --- passage search ---------------------------------------------------------

    def ranked_passages(
        self,
        principal_id: str,
        project_id: str,
        *,
        query: ParsedQuery,
        drive_id: str | None,
        item_id: str | None,
        historical: bool,
        after: tuple[int, str, str, str, int] | None,
        limit: int,
    ) -> list[PassageHit]:
        matched = _matched_passages(principal_id, project_id, query)
        ob = content_objects
        base: Select[Any] | None
        if historical:
            # "Historical" is decided by the item's current INDEX eTag, not by
            # the CONTENT projection: a version whose eTag is the current one is
            # never historical, whether or not the projection holds it.
            still_current = (
                select(current.c.item_id)
                .where(
                    matching_partition_criterion(current, ob),
                    current.c.project_id == ob.c.project_id,
                    current.c.drive_id == ob.c.drive_id,
                    current.c.item_id == ob.c.item_id,
                    current.c.source_etag == ob.c.source_etag,
                )
                .exists()
            )
            base = self._historical_passage_select(principal_id, project_id).where(
                ~still_current, ~self._withheld_item(ob)
            )
            # Each historical passage is cited by its own version's newest
            # observation (name and webUrl), not the item's latest.
            base = base.add_columns(
                func.coalesce(
                    self._version_observation(ob, "web_url"),
                    ob.c.source_web_url,
                ).label("item_web_url"),
                self._version_observation(ob, "item_name").label("item_name"),
                self._version_observation(ob, "tree_path").label("item_tree_path"),
                literal_column("NULL").label("item_doc_type"),
                literal_column("NULL").label("index_head"),
                false().label("selected"),
            )
            if drive_id is not None:
                base = base.where(ob.c.drive_id == drive_id)
            if item_id is not None:
                base = base.where(ob.c.item_id == item_id)
        else:
            base = self._current_passage_select(
                principal_id, project_id, drive_id=drive_id, item_id=item_id, selected_only=True
            )
            if base is None:
                return []
        inner = (
            base.add_columns(matched.c.score)
            .where(
                # The CTE carries the passages' own partition column (typed as the
                # table it selects from, as `constraint_signals` does for an alias).
                matching_partition_criterion(typing.cast(Table, matched), passages),
                matched.c.project_id == passages.c.project_id,
                matched.c.version_key == passages.c.version_key,
                matched.c.ordinal == passages.c.ordinal,
            )
            .subquery()
        )
        conditions: list[ColumnElement[bool]] = []
        if after is not None:
            s, d, i, v, o = after
            conditions.append(
                or_(
                    inner.c.score < s,
                    and_(
                        inner.c.score == s,
                        tuple_(
                            inner.c.drive_id, inner.c.item_id, inner.c.version_key, inner.c.ordinal
                        )
                        > tuple_(literal(d), literal(i), literal(v), literal(o)),
                    ),
                )
            )
        ranked = (
            select(inner)
            .where(*conditions)
            .order_by(
                inner.c.score.desc(),
                inner.c.drive_id,
                inner.c.item_id,
                inner.c.version_key,
                inner.c.ordinal,
            )
            .limit(limit)
        )
        if historical:
            statement = ranked
        else:
            # The current file's name, URL, path and enrichment doc type for the
            # `limit` ranked rows only (cc1 F3): looked up after the limit, not
            # for every matched passage before the sort.
            page = ranked.subquery()
            same = (
                self._mine(current, principal_id, project_id),
                current.c.drive_id == page.c.drive_id,
                current.c.item_id == page.c.item_id,
                current.c.source_etag == page.c.source_etag,
            )
            statement = select(
                page,
                select(current.c.item_name).where(*same).scalar_subquery().label("item_name"),
                select(current.c.web_url).where(*same).scalar_subquery().label("item_web_url"),
                select(current.c.tree_path).where(*same).scalar_subquery().label("item_tree_path"),
                select(current.c.doc_type).where(*same).scalar_subquery().label("item_doc_type"),
            ).order_by(
                page.c.score.desc(),
                page.c.drive_id,
                page.c.item_id,
                page.c.version_key,
                page.c.ordinal,
            )
        return [
            PassageHit(
                score=int(row.score),
                drive_id=row.drive_id,
                item_id=row.item_id,
                library_side=row.library_side,
                item_name=row.item_name,
                web_url=row.item_web_url,
                source_etag=row.source_etag,
                source_sha256=row.source_sha256,
                version_key=row.version_key,
                extraction_profile=row.extraction_profile,
                extractor_version=row.extractor_version,
                object_coverage=row.coverage,
                inspected_units=_int(row.inspected_units),
                total_units=_int(row.total_units),
                source_verified_utc=row.source_verified_utc.isoformat(),
                ordinal=row.ordinal,
                locator=row.locator,
                text=row.text,
                extraction_method=row.extraction_method,
                passage_coverage=row.passage_coverage,
                selected_variant=bool(row.selected),
                content_publication_id=row.content_publication_id,
                index_publication_id=row.index_head,
                historical=historical,
                tree_path=row.item_tree_path,
                doc_type=row.item_doc_type,
            )
            for row in self._connection.execute(statement)
        ]

    # --- semantic (WP-PDI-4) ------------------------------------------------------

    def semantic_candidates(
        self,
        principal_id: str,
        project_id: str,
        *,
        query_vector: Sequence[float],
        model: str,
        drive_id: str | None,
        item_id: str | None,
        prefer: ParsedQuery,
        must_match: ParsedQuery | None,
        exclude: ParsedQuery | None = None,
        candidate_limit: int,
        keep: int,
    ) -> tuple[list[SemanticPassage], bool]:
        """The `keep` current passages closest to `query_vector`, and whether the
        candidate bound cut the corpus.

        The candidates are the guarded current passages (exact current version,
        never withheld, CONTENT enabled, binding verified) under the structured
        filters; with `must_match` only those containing all its groups (the
        subject or identifier constraint), and with `exclude` none matching it
        (hybrid's lexical tier, paged separately). They are joined to their
        indexed chunks under `model` and the query's dimension. At most
        `candidate_limit` chunks are decoded, in two capped phases that never rank
        the whole project: first the chunks of passages matching any `prefer`
        group (the GIN `@@` predicate), in key order; then the remaining chunks in
        the index's own order (source id, chunk number). Each passage keeps its
        best chunk; a chunk whose stored text digest no longer matches its slice
        of the stored passage is dropped.
        """
        dims = len(query_vector)
        if dims == 0 or keep < 1 or candidate_limit < 1:
            return [], False
        base = self._current_passage_select(
            principal_id, project_id, drive_id=drive_id, item_id=item_id, selected_only=True
        )
        if base is None:
            return [], False
        cc = content_current
        same = (
            matching_partition_criterion(current, cc),
            current.c.project_id == cc.c.project_id,
            current.c.drive_id == cc.c.drive_id,
            current.c.item_id == cc.c.item_id,
            current.c.source_etag == cc.c.source_etag,
        )
        vector = _passage_vector()
        base = base.add_columns(
            select(current.c.item_name).where(*same).scalar_subquery().label("item_name"),
            select(current.c.web_url).where(*same).scalar_subquery().label("item_web_url"),
            select(current.c.tree_path).where(*same).scalar_subquery().label("item_tree_path"),
            select(current.c.doc_type).where(*same).scalar_subquery().label("item_doc_type"),
        )
        if must_match is not None:
            base = base.where(vector.op("@@")(_filter_query(must_match)))
        if exclude is not None:
            base = base.where(~vector.op("@@")(_filter_query(exclude)))
        context = capture_context(principal_id)
        ch = embedding_chunks

        def chunk_rows(statement: Select[Any], *, by_chunk: bool, limit: int) -> list[Any]:
            inner = statement.subquery()
            order = (
                (ch.c.source_id, ch.c.chunk_no)
                if by_chunk
                else (
                    inner.c.drive_id,
                    inner.c.item_id,
                    inner.c.version_key,
                    inner.c.ordinal,
                    ch.c.chunk_no,
                )
            )
            return list(
                self._connection.execute(
                    select(
                        inner,
                        ch.c.chunk_no,
                        ch.c.dims,
                        ch.c.vector,
                        ch.c.locator.label("chunk_locator"),
                        ch.c.text_digest,
                    )
                    .select_from(
                        inner.join(
                            ch,
                            and_(
                                partition_criterion(ch, context),
                                chunk_of_passage(inner, model=model),
                                ch.c.dims == dims,
                            ),
                        )
                    )
                    .order_by(*order)
                    .limit(limit)
                )
            )

        rows: list[Any] = []
        truncated = False
        if prefer.groups:
            rows = chunk_rows(
                base.where(vector.op("@@")(_rank_query(prefer))),
                by_chunk=False,
                limit=candidate_limit + 1,
            )
            if len(rows) > candidate_limit:
                rows, truncated = rows[:candidate_limit], True
        if not truncated:
            seen = {
                (row.drive_id, row.item_id, row.version_key, row.ordinal, row.chunk_no)
                for row in rows
            }
            room = candidate_limit - len(rows)
            rest = [
                row
                for row in chunk_rows(base, by_chunk=True, limit=room + len(seen) + 1)
                if (row.drive_id, row.item_id, row.version_key, row.ordinal, row.chunk_no)
                not in seen
            ]
            if len(rest) > room:
                rest, truncated = rest[:room], True
            rows.extend(rest)
        query = unpack_vector(pack_vector(query_vector), dims)
        mul = operator.mul
        best: dict[tuple[str, str, str, int], tuple[float, Any]] = {}
        for row in rows:
            span = _chunk_span(row.chunk_locator, len(row.text))
            if span is None:
                continue
            start, end = span
            if hashlib.sha256(row.text[start:end].encode("utf-8")).hexdigest() != row.text_digest:
                continue
            cosine = sum(map(mul, query, unpack_vector(row.vector, row.dims)))
            key = (row.drive_id, row.item_id, row.version_key, row.ordinal)
            held = best.get(key)
            if held is None or cosine > held[0]:
                best[key] = (cosine, row)
        chosen = heapq.nsmallest(keep, best.items(), key=lambda item: (-item[1][0], item[0]))
        found: list[SemanticPassage] = []
        for _key, (cosine, row) in chosen:
            start, end = _chunk_span(row.chunk_locator, len(row.text)) or (0, len(row.text))
            found.append(
                SemanticPassage(
                    hit=_current_passage_hit(row),
                    cosine=float(cosine),
                    chunk_no=row.chunk_no,
                    start_char=start,
                    end_char=end,
                )
            )
        return found, truncated

    def semantic_coverage(
        self, principal_id: str, project_id: str, *, model: str
    ) -> SemanticCoverage:
        if not self._content_enabled(principal_id, project_id):
            return SemanticCoverage(eligible=0, indexed=0)
        return semantic_coverage(self._connection, principal_id, project_id, model=model)

    def semantic_state(self, principal_id: str, project_id: str) -> SemanticState | None:
        return semantic_state(self._connection, principal_id, project_id)

    # --- WP-PDI-17: the served-state pins --------------------------------------------

    def _digest(
        self,
        table: Table,
        columns: Sequence[ColumnElement[Any]],
        where: Sequence[ColumnElement[bool]],
    ) -> str:
        """`<rows>:<md5>` of `columns` over the rows `where` selects, in column order."""
        line = func.concat_ws(
            "|", *(func.coalesce(cast(column, Text), literal("\\N")) for column in columns)
        )
        ordered = aggregate_order_by(literal_column("E'\\n'"), *columns)
        row = self._connection.execute(
            select(func.count(), func.md5(func.coalesce(func.string_agg(line, ordered), "")))
            .select_from(table)
            .where(*where)
        ).one()
        return f"{int(row[0])}:{row[1]}"

    def served_state(self, principal_id: str, project_id: str) -> dict[str, str]:
        mine = SqlProjectDocumentStore._mine
        withheld = content_withheld
        members = project_document_family_members
        relations = project_document_relations
        relation_states = project_document_relation_states
        semantic = project_document_semantic_states
        writer = project_document_content_writer_items
        bindings = project_document_mirror_bindings
        chunk_scope = (
            partition_criterion(embedding_chunks, capture_context(principal_id)),
            embedding_chunks.c.project_id == project_id,
            embedding_chunks.c.source_kind == SemanticSourceKind.PROJECT_DOCUMENT_PASSAGE.value,
        )
        found = {
            "presence": (
                (items.c.drive_id, items.c.item_id, items.c.presence),
                (mine(items, principal_id, project_id),),
            ),
            "withheld": (
                (
                    withheld.c.drive_id,
                    withheld.c.item_id,
                    withheld.c.withholding,
                    withheld.c.admission_id,
                    withheld.c.row_no,
                ),
                (mine(withheld, principal_id, project_id),),
            ),
            "current": (
                (
                    current.c.drive_id,
                    current.c.item_id,
                    current.c.source_etag,
                    current.c.index_publication_id,
                    current.c.enrichment_publication_id,
                    current.c.enrichment_join,
                ),
                (mine(current, principal_id, project_id),),
            ),
            "content_current": (
                (
                    content_current.c.drive_id,
                    content_current.c.item_id,
                    content_current.c.version_key,
                    content_current.c.selected,
                    content_current.c.content_publication_id,
                ),
                (mine(content_current, principal_id, project_id),),
            ),
            "object_states": (
                (states.c.version_key, states.c.status),
                (mine(states, principal_id, project_id),),
            ),
            # Corrective cycle 2 (R1): `_native_binding_holds` reads these two at
            # query time; either moves in place, with no admission or publication.
            "writer": (
                (
                    writer.c.build_key,
                    writer.c.drive_id,
                    writer.c.item_id,
                    writer.c.version_key,
                    writer.c.status,
                    writer.c.source_etag,
                    writer.c.sha256,
                ),
                (mine(writer, principal_id, project_id),),
            ),
            "bindings": (
                (
                    bindings.c.drive_id,
                    bindings.c.item_id,
                    bindings.c.status,
                    bindings.c.source_etag,
                    bindings.c.sha256,
                ),
                (mine(bindings, principal_id, project_id),),
            ),
            "semantic_state": (
                (
                    semantic.c.project_id,
                    semantic.c.enabled,
                    semantic.c.model,
                    semantic.c.runtime_version,
                    semantic.c.index_version,
                    semantic.c.eligible_passages,
                    semantic.c.indexed_passages,
                ),
                (mine(semantic, principal_id, project_id),),
            ),
            "chunks": (
                (
                    embedding_chunks.c.source_id,
                    embedding_chunks.c.source_version,
                    embedding_chunks.c.chunk_no,
                    embedding_chunks.c.model,
                    embedding_chunks.c.text_digest,
                    embedding_chunks.c.chunking_version,
                ),
                chunk_scope,
            ),
            "relation_state": (
                (
                    relation_states.c.project_id,
                    relation_states.c.rules_version,
                    relation_states.c.input_digest,
                ),
                (mine(relation_states, principal_id, project_id),),
            ),
            "relations": (
                (
                    relations.c.relation_id,
                    relations.c.status,
                    relations.c.status_reason,
                    relations.c.source_version,
                    relations.c.target_version,
                ),
                (mine(relations, principal_id, project_id),),
            ),
            "families": (
                (
                    members.c.family_id,
                    members.c.drive_id,
                    members.c.item_id,
                    members.c.source_etag,
                    members.c.status,
                ),
                (mine(members, principal_id, project_id),),
            ),
        }
        tables: dict[str, Table] = {
            "presence": items,
            "withheld": withheld,
            "current": current,
            "content_current": content_current,
            "object_states": states,
            "writer": writer,
            "bindings": bindings,
            "semantic_state": semantic,
            "chunks": embedding_chunks,
            "relation_state": relation_states,
            "relations": relations,
            "families": members,
        }
        digests = {
            name: self._digest(tables[name], cols, where) for name, (cols, where) in found.items()
        }

        def joined(*names: str) -> str:
            return "/".join(digests[name] for name in names)

        return {
            "presence": joined("presence", "withheld"),
            "served": joined("current", "content_current", "object_states"),
            "native": joined("writer", "bindings"),
            "semantic": joined("semantic_state", "chunks"),
            "relations": joined("relation_state", "relations", "families"),
        }

    # --- consumer health (WP-PDI-7, PDI-PLAT-18) -----------------------------------

    def _counted(self, statement: Any) -> dict[str, int]:  # noqa: ANN401
        return {
            str(row[0]): int(row[1])
            for row in self._connection.execute(statement)
            if row[0] is not None
        }

    def _job_health(
        self,
        principal_id: str,
        project_id: str,
        table: Any,  # noqa: ANN401
        *,
        success: Any,  # noqa: ANN401
        retry: Sequence[Any],
        unsettled: Sequence[str],
        superseded: Any = None,  # noqa: ANN401
    ) -> tuple[dict[str, int], dict[str, int], Row[Any]]:
        mine = self._mine(table, principal_id, project_id)
        if superseded is not None:
            mine = and_(mine, not_(superseded))
        by_status = self._counted(
            select(table.c.status, func.count()).where(mine).group_by(table.c.status)
        )
        reasons = self._counted(
            select(table.c.reason, func.count())
            .where(mine, table.c.status.in_(sorted(unsettled)))
            .group_by(table.c.reason)
        )
        times = self._connection.execute(
            select(
                func.max(case((table.c.attempts > 0, table.c.updated_at))).label("attempt"),
                func.max(success).label("success"),
                *(func.min(column).label(f"retry_{n}") for n, column in enumerate(retry)),
            ).where(mine)
        ).one()
        return by_status, reasons, times

    def consumer_health(self, principal_id: str, project_id: str) -> ConsumerHealth:
        def earliest(row: Row[Any], count: int) -> Any:  # noqa: ANN401
            values = row._mapping
            found = [values[f"retry_{n}"] for n in range(count) if values[f"retry_{n}"] is not None]
            return min(found) if found else None

        jobs = project_document_extraction_jobs
        by_status, reasons, times = self._job_health(
            principal_id,
            project_id,
            jobs,
            success=jobs.c.staged_at,
            retry=(jobs.c.next_attempt_at,),
            unsettled=("deferred", "failed", "partial", "unsupported"),
            superseded=_superseded(jobs),
        )
        mine = and_(self._mine(jobs, principal_id, project_id), not_(_superseded(jobs)))
        blocked_reason = func.coalesce(jobs.c.reason, literal("no_retry_time")).label("reason")
        extraction = JobQueueHealth(
            by_status=by_status,
            reasons=reasons,
            last_attempt_at=times.attempt,
            last_success_at=times.success,
            next_retry_at=earliest(times, 1),
            detail={
                # Deferred jobs no retry moves: they wait on an operator action.
                "blocked_by_reason": self._counted(
                    select(blocked_reason, func.count())
                    .where(
                        mine,
                        jobs.c.status == "deferred",
                        or_(
                            jobs.c.reason.in_(sorted(EXTRACTION_BLOCKING_REASONS)),
                            jobs.c.next_attempt_at.is_(None),
                        ),
                    )
                    .group_by(blocked_reason)
                ),
            },
        )
        jobs = project_document_classification_jobs
        by_status, reasons, times = self._job_health(
            principal_id,
            project_id,
            jobs,
            success=jobs.c.classified_at,
            retry=(jobs.c.next_attempt_at, jobs.c.model_next_attempt_at),
            unsettled=("failed",),
            superseded=_superseded(jobs),
        )
        mine = and_(self._mine(jobs, principal_id, project_id), not_(_superseded(jobs)))
        classification = JobQueueHealth(
            by_status=by_status,
            reasons=reasons,
            last_attempt_at=times.attempt,
            last_success_at=times.success,
            next_retry_at=earliest(times, 2),
            detail={
                "by_model_state": self._counted(
                    select(jobs.c.model_state, func.count())
                    .where(mine)
                    .group_by(jobs.c.model_state)
                ),
            },
        )
        writer = project_document_content_writer_states
        row = self._connection.execute(
            select(writer).where(self._mine(writer, principal_id, project_id))
        ).first()
        return ConsumerHealth(
            extraction=extraction,
            classification=classification,
            writer=None
            if row is None
            else WriterHealth(
                claimed=bool(row.enabled),
                attempts=int(row.attempts),
                failures=int(row.failures),
                failure_code=row.failure_code,
                last_pass_at=row.last_pass_at,
                last_outcome=row.last_outcome,
                next_attempt_at=row.next_attempt_at,
                last_publication_id=row.last_publication_id,
                last_admitted_publication_id=row.last_admitted_publication_id,
            ),
        )

    # --- one item ---------------------------------------------------------------

    def item_record(
        self, principal_id: str, project_id: str, drive_id: str, item_id: str
    ) -> ItemRecord | None:
        row = self._connection.execute(
            select(
                items.c.drive_id,
                items.c.item_id,
                items.c.library_side,
                items.c.item_kind,
                items.c.presence,
                self._withheld(items).label("withheld"),
            ).where(
                self._mine(items, principal_id, project_id),
                items.c.drive_id == drive_id,
                items.c.item_id == item_id,
            )
        ).first()
        if row is None:
            return None
        return ItemRecord(
            drive_id=row.drive_id,
            item_id=row.item_id,
            library_side=row.library_side,
            item_kind=row.item_kind,
            presence=row.presence,
            withheld=bool(row.withheld) or row.presence in WITHHOLD_PRESENCE,
        )

    @staticmethod
    def _version_observation(
        table: Any,  # noqa: ANN401 - a SQLAlchemy Table
        column: str,
    ) -> ColumnElement[Any]:
        """Column `column` of the newest observation of `table`'s (drive, item, eTag) (correlated).

        `correlate_except(observations, admissions)`: the enclosing historical
        select joins `admissions` itself, and SQLAlchemy would otherwise
        auto-correlate this subquery's own FROM away.
        """
        o, a = observations, admissions
        return (
            select(o.c[column])
            .select_from(
                o.join(
                    a,
                    and_(
                        matching_partition_criterion(o, a),
                        a.c.project_id == o.c.project_id,
                        a.c.admission_id == o.c.admission_id,
                    ),
                )
            )
            .where(
                matching_partition_criterion(o, table),
                o.c.project_id == table.c.project_id,
                o.c.drive_id == table.c.drive_id,
                o.c.item_id == table.c.item_id,
                o.c.source_etag == table.c.source_etag,
            )
            .order_by(a.c.source_observed_utc.desc(), a.c.admission_id.desc())
            .limit(1)
            .correlate_except(o, a)
            .scalar_subquery()
        )

    def _observation_select(
        self, principal_id: str, project_id: str, drive_id: str, item_id: str
    ) -> Select[Any]:
        o, a = observations, admissions
        return (
            select(
                o.c.admission_id,
                a.c.publication_id,
                a.c.state,
                a.c.source_observed_utc,
                o.c.source_etag,
                o.c.item_name,
                o.c.tree_path,
                o.c.web_url,
                o.c.size_bytes,
                o.c.last_modified_utc,
                o.c.match_status,
                o.c.etag_conflict,
            )
            .select_from(
                o.join(
                    a,
                    and_(
                        matching_partition_criterion(o, a),
                        a.c.project_id == o.c.project_id,
                        a.c.admission_id == o.c.admission_id,
                    ),
                )
            )
            .where(
                self._mine(o, principal_id, project_id),
                o.c.drive_id == drive_id,
                o.c.item_id == item_id,
                ~self._withheld_item(o),
            )
        )

    @staticmethod
    def _history_row(row: Row[Any]) -> HistoryRow:
        return HistoryRow(
            admission_id=row.admission_id,
            publication_id=row.publication_id,
            admission_state=row.state,
            source_observed_utc=row.source_observed_utc.isoformat(),
            source_etag=row.source_etag,
            item_name=row.item_name,
            tree_path=row.tree_path,
            web_url=row.web_url,
            size_bytes=row.size_bytes,
            last_modified_utc=row.last_modified_utc,
            match_status=row.match_status,
            etag_conflict=row.etag_conflict,
        )

    def item_history(
        self, principal_id: str, project_id: str, drive_id: str, item_id: str, *, limit: int
    ) -> list[HistoryRow]:
        """The item's newest `limit` distinct versions (change points), newest first.

        A change point is the first observation of a new (eTag, path, name, match
        status) state; the unchanged generations in between are collapsed before
        the limit applies, so an old version stays reachable however many
        unchanged generations followed it.
        """
        a = admissions
        o = observations
        order = (a.c.source_observed_utc, a.c.admission_id)
        observed = (
            self._observation_select(principal_id, project_id, drive_id, item_id)
            .add_columns(
                *(
                    func.lag(column).over(order_by=order).label(f"previous_{column.key}")
                    for column in (o.c.source_etag, o.c.tree_path, o.c.item_name, o.c.match_status)
                ),
                func.row_number().over(order_by=order).label("position"),
            )
            .subquery()
        )
        changed = or_(
            observed.c.position == 1,
            *(
                observed.c[name].is_distinct_from(observed.c[f"previous_{name}"])
                for name in ("source_etag", "tree_path", "item_name", "match_status")
            ),
        )
        statement = (
            select(observed)
            .where(changed)
            .order_by(observed.c.source_observed_utc.desc(), observed.c.admission_id.desc())
            .limit(limit)
        )
        return [self._history_row(row) for row in self._connection.execute(statement)]

    def item_version(
        self, principal_id: str, project_id: str, drive_id: str, item_id: str, source_etag: str
    ) -> HistoryRow | None:
        """The newest admitted observation of the item at `source_etag`, if any."""
        a, o = admissions, observations
        row = self._connection.execute(
            self._observation_select(principal_id, project_id, drive_id, item_id)
            .where(o.c.source_etag == source_etag)
            .order_by(a.c.source_observed_utc.desc(), a.c.admission_id.desc())
            .limit(1)
        ).first()
        return None if row is None else self._history_row(row)

    def item_variants(
        self, principal_id: str, project_id: str, drive_id: str, item_id: str
    ) -> list[VariantRow]:
        ob, s, a = content_objects, states, admissions
        if not self._content_enabled(principal_id, project_id):
            # A disabled kind lists no variant (no digest, no passage count).
            return []
        cc = content_current
        current_row = (
            select(cc.c.selected)
            .where(
                matching_partition_criterion(cc, ob),
                cc.c.project_id == ob.c.project_id,
                cc.c.version_key == ob.c.version_key,
            )
            .scalar_subquery()
        )
        statement = (
            select(
                ob.c.version_key,
                ob.c.source_etag,
                ob.c.source_sha256,
                ob.c.extraction_profile,
                ob.c.extractor_version,
                ob.c.coverage,
                ob.c.inspected_units,
                ob.c.total_units,
                ob.c.gaps,
                ob.c.passage_count,
                ob.c.source_verified_utc,
                a.c.publication_id,
                current_row.label("selected"),
            )
            .select_from(
                ob.join(
                    s,
                    and_(
                        matching_partition_criterion(ob, s),
                        s.c.project_id == ob.c.project_id,
                        s.c.version_key == ob.c.version_key,
                    ),
                ).join(
                    a,
                    and_(
                        matching_partition_criterion(ob, a),
                        a.c.project_id == ob.c.project_id,
                        a.c.admission_id == ob.c.admission_id,
                    ),
                )
            )
            .where(
                self._mine(ob, principal_id, project_id),
                ob.c.drive_id == drive_id,
                ob.c.item_id == item_id,
                s.c.status == ObjectStatus.VALID.value,
                ~self._withheld_item(ob),
            )
            .order_by(ob.c.source_verified_utc.desc(), ob.c.version_key)
        )
        rows = [
            VariantRow(
                version_key=row.version_key,
                source_etag=row.source_etag,
                source_sha256=row.source_sha256,
                extraction_profile=row.extraction_profile,
                extractor_version=row.extractor_version,
                coverage=row.coverage,
                inspected_units=_int(row.inspected_units),
                total_units=_int(row.total_units),
                gaps=_gaps(row.gaps),
                passage_count=int(row.passage_count),
                content_publication_id=row.publication_id,
                source_verified_utc=row.source_verified_utc.isoformat(),
                current=row.selected is not None,
                selected=bool(row.selected),
            )
            for row in self._connection.execute(statement)
        ]
        return sorted(rows, key=lambda row: (not row.selected, not row.current))

    def located_passages(
        self,
        principal_id: str,
        project_id: str,
        drive_id: str,
        item_id: str,
        *,
        version_key: str | None,
        locators: Sequence[str],
    ) -> list[PassageEvidence]:
        if not locators:
            return []
        if version_key is None:
            base = self._current_passage_select(
                principal_id, project_id, drive_id=drive_id, item_id=item_id, selected_only=True
            )
            if base is None:
                return []
            statement = base.where(passages.c.locator.in_(list(locators))).order_by(
                passages.c.ordinal
            )
            return [_passage_evidence(row) for row in self._connection.execute(statement)]
        # A version the CONTENT projection holds as current is read through the
        # current select (current labels and INDEX head), selected or not.
        current_base = self._current_passage_select(
            principal_id, project_id, drive_id=drive_id, item_id=item_id, selected_only=False
        )
        if current_base is None:
            return []
        current_rows = self._connection.execute(
            current_base.where(
                content_current.c.version_key == version_key,
                passages.c.locator.in_(list(locators)),
            ).order_by(passages.c.ordinal)
        ).all()
        if current_rows:
            return [_passage_evidence(row) for row in current_rows]
        ob = content_objects
        statement = (
            self._historical_passage_select(principal_id, project_id)
            .where(
                ob.c.drive_id == drive_id,
                ob.c.item_id == item_id,
                ob.c.version_key == version_key,
                passages.c.locator.in_(list(locators)),
                ~self._withheld_item(ob),
            )
            .order_by(passages.c.ordinal)
        )
        return [_historical_evidence(row) for row in self._connection.execute(statement)]

    # --- changes and coverage ---------------------------------------------------

    def generation_items(
        self,
        principal_id: str,
        project_id: str,
        admission_id: str,
        keys: Sequence[tuple[str, str]] | None = None,
    ) -> dict[tuple[str, str], ObservedItem]:
        o = observations
        if keys is not None and not keys:
            return {}
        statement = select(
            o.c.drive_id,
            o.c.item_id,
            o.c.library_side,
            o.c.item_kind,
            o.c.match_status,
            o.c.source_etag,
            o.c.size_bytes,
            o.c.tree_path,
            o.c.item_name,
            o.c.last_modified_utc,
            o.c.web_url,
        ).where(self._mine(o, principal_id, project_id), o.c.admission_id == admission_id)
        if keys is not None:
            statement = statement.where(
                tuple_(o.c.drive_id, o.c.item_id).in_([tuple(key) for key in keys])
            )
        return {
            (row.drive_id, row.item_id): ObservedItem(
                side=row.library_side,
                item_kind=row.item_kind,
                live=row.match_status == LIVE,
                source_etag=row.source_etag,
                size_bytes=row.size_bytes,
                tree_path=row.tree_path,
                item_name=row.item_name,
                last_modified_utc=row.last_modified_utc,
                web_url=row.web_url or "",
            )
            for row in self._connection.execute(statement)
        }

    def admission_before(
        self, principal_id: str, project_id: str, kind: PublicationKind, admission_id: str
    ) -> str | None:
        """The activated `kind` admission observed immediately before `admission_id`."""
        a = admissions
        target = self._connection.execute(
            select(a.c.source_observed_utc, a.c.admission_id).where(
                self._mine(a, principal_id, project_id),
                a.c.kind == kind.value,
                a.c.admission_id == admission_id,
            )
        ).first()
        if target is None:
            return None
        value = self._connection.execute(
            select(a.c.admission_id)
            .where(
                self._mine(a, principal_id, project_id),
                a.c.kind == kind.value,
                a.c.activated_at.is_not(None),
                tuple_(a.c.source_observed_utc, a.c.admission_id)
                < tuple_(literal(target.source_observed_utc), literal(target.admission_id)),
            )
            .order_by(a.c.source_observed_utc.desc(), a.c.admission_id.desc())
            .limit(1)
        ).scalar_one_or_none()
        return value if isinstance(value, str) else None

    def _generation_pair(
        self,
        principal_id: str,
        project_id: str,
        from_admission_id: str,
        to_admission_id: str,
        *,
        drive_id: str | None,
        library: str | None,
        modified_from: str | None,
        modified_to: str | None,
    ) -> tuple[Any, Any, list[ColumnElement[bool]], ColumnElement[str], ColumnElement[str]]:
        """Both generations' rows full-outer-joined per (drive, item), and the shared filters.

        The candidate predicate is a superset of what `diff_generations` reports
        (either side live and the pair not identical on live, eTag, size and
        path); the exact events are still the PDI-1 diff's, of the page's keys.
        """
        o = observations
        columns = (
            o.c.drive_id,
            o.c.item_id,
            o.c.library_side,
            o.c.item_kind,
            o.c.match_status,
            o.c.source_etag,
            o.c.size_bytes,
            o.c.tree_path,
            o.c.last_modified_utc,
        )
        before = (
            select(*columns)
            .where(self._mine(o, principal_id, project_id), o.c.admission_id == from_admission_id)
            .subquery("before_generation")
        )
        after = (
            select(*columns)
            .where(self._mine(o, principal_id, project_id), o.c.admission_id == to_admission_id)
            .subquery("after_generation")
        )
        drive = func.coalesce(after.c.drive_id, before.c.drive_id)
        item = func.coalesce(after.c.item_id, before.c.item_id)
        was = before.c.match_status == LIVE
        now = after.c.match_status == LIVE
        identical = and_(
            was,
            now,
            before.c.source_etag == after.c.source_etag,
            before.c.size_bytes == after.c.size_bytes,
            before.c.tree_path == after.c.tree_path,
        )
        side = case((now, after.c.library_side), else_=before.c.library_side)
        shown_modified = case(
            (after.c.drive_id.is_not(None), after.c.last_modified_utc),
            else_=before.c.last_modified_utc,
        )
        withheld = or_(
            select(items.c.item_id)
            .where(
                self._mine(items, principal_id, project_id),
                items.c.drive_id == drive,
                items.c.item_id == item,
                items.c.presence.in_(sorted(WITHHOLD_PRESENCE)),
            )
            .exists(),
            select(content_withheld.c.item_id)
            .where(
                self._mine(content_withheld, principal_id, project_id),
                content_withheld.c.drive_id == drive,
                content_withheld.c.item_id == item,
            )
            .exists(),
        )
        conditions: list[ColumnElement[bool]] = [
            or_(func.coalesce(was, false()), func.coalesce(now, false())),
            ~func.coalesce(identical, false()),
            ~withheld,
        ]
        if drive_id is not None:
            conditions.append(drive == drive_id)
        if library is not None:
            conditions.append(func.lower(side) == library.lower())
        conditions.extend(_modified_between(shown_modified, modified_from, modified_to))
        joined = before.join(
            after,
            and_(before.c.drive_id == after.c.drive_id, before.c.item_id == after.c.item_id),
            full=True,
        )
        return joined, (before, after), conditions, drive, item

    def changed_item_keys(
        self,
        principal_id: str,
        project_id: str,
        from_admission_id: str,
        to_admission_id: str,
        *,
        drive_id: str | None,
        library: str | None,
        modified_from: str | None,
        modified_to: str | None,
        at_or_after: tuple[str, str] | None,
        limit: int,
    ) -> list[tuple[str, str]]:
        """At most `limit` candidate changed keys in (drive, item) order, keyset paged."""
        joined, _, conditions, drive, item = self._generation_pair(
            principal_id,
            project_id,
            from_admission_id,
            to_admission_id,
            drive_id=drive_id,
            library=library,
            modified_from=modified_from,
            modified_to=modified_to,
        )
        if at_or_after is not None:
            conditions.append(
                tuple_(drive, item) >= tuple_(literal(at_or_after[0]), literal(at_or_after[1]))
            )
        statement = (
            select(drive.label("drive_id"), item.label("item_id"))
            .select_from(joined)
            .where(*conditions)
            .order_by(drive, item)
            .limit(limit)
        )
        return [(row.drive_id, row.item_id) for row in self._connection.execute(statement)]

    def change_counts(
        self,
        principal_id: str,
        project_id: str,
        from_admission_id: str,
        to_admission_id: str,
        *,
        drive_id: str | None,
        library: str | None,
        modified_from: str | None,
        modified_to: str | None,
        keys: Sequence[tuple[str, str]] | None = None,
    ) -> dict[str, int]:
        """Event counts per kind, aggregated in SQL (the PDI-1 diff's rules, restated).

        `tests/database/test_project_document_reads.py` proves these equal the
        events every page of the diff emits. With `keys` (WP-PDI-16, R4) only
        those (drive, item) keys are counted.
        """
        if keys is not None and not keys:
            return {}
        joined, (before, after), conditions, drive, item = self._generation_pair(
            principal_id,
            project_id,
            from_admission_id,
            to_admission_id,
            drive_id=drive_id,
            library=library,
            modified_from=modified_from,
            modified_to=modified_to,
        )
        was = func.coalesce(before.c.match_status == LIVE, false())
        now = func.coalesce(after.c.match_status == LIVE, false())
        both = and_(was, now)
        if keys is not None:
            conditions.append(
                tuple_(drive, item).in_(
                    [tuple_(literal(d), literal(i)) for d, i in sorted(set(keys))]
                )
            )
        rules: dict[ChangeKind, ColumnElement[bool]] = {
            ChangeKind.ADDED: and_(now, ~was),
            ChangeKind.NOT_OBSERVED: and_(was, ~now),
            ChangeKind.ETAG_CHANGED: and_(both, before.c.source_etag != after.c.source_etag),
            ChangeKind.ETAG_CONFLICT: and_(
                both,
                before.c.source_etag == after.c.source_etag,
                after.c.item_kind == "file",
                after.c.source_etag != "",
                before.c.size_bytes != after.c.size_bytes,
            ),
            ChangeKind.PATH_MOVED: and_(both, before.c.tree_path != after.c.tree_path),
        }
        row = self._connection.execute(
            select(*(func.count().filter(rule).label(kind.value) for kind, rule in rules.items()))
            .select_from(joined)
            .where(*conditions)
        ).one()
        counts: Counter[str] = Counter()
        for kind in rules:
            value = int(row._mapping[kind.value])
            if value:
                counts[kind.value] = value
        return dict(counts)

    def library_coverage(self, principal_id: str, project_id: str) -> list[LibraryCoverage]:
        guard = self._current_guard(principal_id, project_id)
        files: dict[tuple[str, str], dict[str, int]] = {}
        for row in self._connection.execute(
            select(
                current.c.library_side,
                current.c.drive_id,
                current.c.enrichment_join,
                func.count().label("files"),
            )
            .where(*guard)
            .group_by(current.c.library_side, current.c.drive_id, current.c.enrichment_join)
        ):
            joins = files.setdefault((row.library_side, row.drive_id), {})
            joins[row.enrichment_join or ""] = int(row.files)
        content: dict[tuple[str, str], dict[str, int]] = {}
        passage_counts: dict[tuple[str, str], int] = {}
        base = self._current_passage_select(principal_id, project_id, selected_only=True)
        if base is not None:
            cc = content_current
            served = (
                select(current.c.item_id)
                .where(
                    *guard,
                    matching_partition_criterion(current, cc),
                    current.c.drive_id == cc.c.drive_id,
                    current.c.item_id == cc.c.item_id,
                    current.c.source_etag == cc.c.source_etag,
                )
                .exists()
            )
            for row in self._connection.execute(
                select(cc.c.library_side, cc.c.drive_id, cc.c.coverage, func.count())
                .where(
                    self._mine(cc, principal_id, project_id),
                    cc.c.selected.is_(True),
                    served,
                    ~self._withheld(cc),
                )
                .group_by(cc.c.library_side, cc.c.drive_id, cc.c.coverage)
            ):
                key = (row.library_side, row.drive_id)
                content.setdefault(key, {})[row.coverage] = int(row[3])
            inner = base.subquery()
            for row in self._connection.execute(
                select(inner.c.library_side, inner.c.drive_id, func.count()).group_by(
                    inner.c.library_side, inner.c.drive_id
                )
            ):
                passage_counts[(row.library_side, row.drive_id)] = int(row[2])
        result: list[LibraryCoverage] = []
        for key in sorted(files.keys() | content.keys()):
            joins = files.get(key, {})
            result.append(
                LibraryCoverage(
                    library_side=key[0],
                    drive_id=key[1],
                    current_files=sum(joins.values()),
                    enriched_files=sum(count for name, count in joins.items() if name),
                    enrichment_joins={name: count for name, count in sorted(joins.items()) if name},
                    content_items=sum(content.get(key, {}).values()),
                    content_coverage=dict(sorted(content.get(key, {}).items())),
                    current_passages=passage_counts.get(key, 0),
                )
            )
        return result


def _chunk_span(locator: object, length: int) -> tuple[int, int] | None:
    """A chunk's `(start_char, end_char)` in its passage, if well formed and inside it."""
    if not isinstance(locator, dict):
        return None
    start, end = locator.get("start_char"), locator.get("end_char")
    if type(start) is not int or type(end) is not int or not 0 <= start < end <= length:
        return None
    return start, end


def _current_passage_hit(row: Row[Any]) -> PassageHit:
    return PassageHit(
        score=0,
        drive_id=row.drive_id,
        item_id=row.item_id,
        library_side=row.library_side,
        item_name=row.item_name,
        web_url=row.item_web_url,
        source_etag=row.source_etag,
        source_sha256=row.source_sha256,
        version_key=row.version_key,
        extraction_profile=row.extraction_profile,
        extractor_version=row.extractor_version,
        object_coverage=row.coverage,
        inspected_units=_int(row.inspected_units),
        total_units=_int(row.total_units),
        source_verified_utc=row.source_verified_utc.isoformat(),
        ordinal=row.ordinal,
        locator=row.locator,
        text=row.text,
        extraction_method=row.extraction_method,
        passage_coverage=row.passage_coverage,
        selected_variant=bool(row.selected),
        content_publication_id=row.content_publication_id,
        index_publication_id=row.index_head,
        historical=False,
        tree_path=getattr(row, "item_tree_path", None),
        doc_type=getattr(row, "item_doc_type", None),
    )

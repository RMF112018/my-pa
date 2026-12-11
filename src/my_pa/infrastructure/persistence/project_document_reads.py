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
passages the `project_document_content_passages_search` GIN expression index
(revision `f7c3a9d1e2b4`), whose exact expression `_PASSAGE_VECTOR` restates.
The query terms are bound parameters of `plainto_tsquery` / `phraseto_tsquery`
only; source text is never interpreted.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Final

from sqlalchemy import (
    BigInteger,
    ColumnElement,
    Select,
    and_,
    case,
    cast,
    false,
    func,
    literal,
    literal_column,
    or_,
    select,
    tuple_,
)
from sqlalchemy.engine import Connection, Row

from my_pa.contracts.ports import ProjectDocumentReadRepository
from my_pa.domain.project_documents.catalog import AdmissionRecord, PassageEvidence
from my_pa.domain.project_documents.content import ObjectStatus
from my_pa.domain.project_documents.contract import LIVE, PublicationKind
from my_pa.domain.project_documents.inventory import Presence
from my_pa.domain.project_documents.reads import (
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
)
from my_pa.infrastructure.persistence.principal_scope import matching_partition_criterion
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

__all__ = ["SqlProjectDocumentReads"]

_SIMPLE: Final[ColumnElement[Any]] = literal_column("'simple'::regconfig")
#: Restates the passage GIN expression index exactly (constants, never parameters).
_SPLIT_FROM: Final[ColumnElement[Any]] = literal_column("'./_-'")
_SPLIT_TO: Final[ColumnElement[Any]] = literal_column("'    '")
_SCORE_SCALE: Final = 1_000_000
#: An exact item id, eTag or whole-name match ranks above any text score.
_EXACT_BOOST: Final = 1_000_000_000


def _passage_vector() -> ColumnElement[Any]:
    return func.to_tsvector(_SIMPLE, func.translate(passages.c.text, _SPLIT_FROM, _SPLIT_TO))


def _group_query(group: QueryGroup) -> ColumnElement[Any]:
    if len(group.tokens) > 1:
        return func.phraseto_tsquery(_SIMPLE, group.phrase)
    expression: ColumnElement[Any] = func.plainto_tsquery(_SIMPLE, group.tokens[0])
    for alternate in group.alternates:
        expression = expression.op("||")(func.plainto_tsquery(_SIMPLE, alternate))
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


def _gaps(value: object) -> tuple[str, ...]:
    return tuple(str(gap) for gap in value) if isinstance(value, list) else ()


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
            conditions.append(current.c.library_side == filters.library)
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
        if filters.modified_from is not None:
            conditions.append(current.c.last_modified_utc >= filters.modified_from)
        if filters.modified_to is not None:
            conditions.append(current.c.last_modified_utc <= filters.modified_to)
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
            .where(or_(matched, exact), *self._filters(filters))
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
        vector = _passage_vector()
        matched = vector.op("@@")(_filter_query(query))
        score = _score(vector, query).label("score")
        ob = content_objects
        base: Select[Any] | None
        if historical:
            cc = content_current
            still_current = (
                select(cc.c.version_key)
                .where(
                    matching_partition_criterion(cc, ob),
                    cc.c.project_id == ob.c.project_id,
                    cc.c.version_key == ob.c.version_key,
                )
                .exists()
            )
            base = self._historical_passage_select(principal_id, project_id).where(
                ~still_current, ~self._withheld_item(ob)
            )
            base = base.add_columns(
                ob.c.source_web_url.label("item_web_url"),
                literal_column("NULL").label("item_name"),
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
            cc = content_current
            same = (
                matching_partition_criterion(current, cc),
                current.c.project_id == cc.c.project_id,
                current.c.drive_id == cc.c.drive_id,
                current.c.item_id == cc.c.item_id,
                current.c.source_etag == cc.c.source_etag,
            )
            base = base.add_columns(
                select(current.c.item_name).where(*same).scalar_subquery().label("item_name"),
                select(current.c.web_url).where(*same).scalar_subquery().label("item_web_url"),
            )
        inner = base.add_columns(score).where(matched).subquery()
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
        statement = (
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
            )
            for row in self._connection.execute(statement)
        ]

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

    def item_history(
        self, principal_id: str, project_id: str, drive_id: str, item_id: str, *, limit: int
    ) -> list[HistoryRow]:
        o, a = observations, admissions
        statement = (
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
            .order_by(a.c.source_observed_utc.desc(), a.c.admission_id.desc())
            .limit(limit)
        )
        return [
            HistoryRow(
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
            for row in self._connection.execute(statement)
        ]

    def item_variants(
        self, principal_id: str, project_id: str, drive_id: str, item_id: str
    ) -> list[VariantRow]:
        ob, s, a = content_objects, states, admissions
        enabled = self._content_enabled(principal_id, project_id)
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
                current=enabled and row.selected is not None,
                selected=enabled and bool(row.selected),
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
        self, principal_id: str, project_id: str, admission_id: str
    ) -> dict[tuple[str, str], ObservedItem]:
        o = observations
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

    def withheld_items(self, principal_id: str, project_id: str) -> frozenset[tuple[str, str]]:
        sticky = self._connection.execute(
            select(items.c.drive_id, items.c.item_id).where(
                self._mine(items, principal_id, project_id),
                items.c.presence.in_(sorted(WITHHOLD_PRESENCE)),
            )
        ).all()
        producer = self._connection.execute(
            select(content_withheld.c.drive_id, content_withheld.c.item_id).where(
                self._mine(content_withheld, principal_id, project_id)
            )
        ).all()
        return frozenset((row.drive_id, row.item_id) for row in (*sticky, *producer))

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

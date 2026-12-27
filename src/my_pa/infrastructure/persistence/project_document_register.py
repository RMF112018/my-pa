"""WP-NIX-2: the native document register and native passage search, read only.

One connection (one transaction), every statement partitioned to the caller's
Principal. The register is assembled from the mirror observations of the
project's enabled roots (SharePoint and native alike), the newest extraction
job of each observed SHA-256 and the newest classification job of that
extraction (`domain.project_documents.register`). Native search ranks the
staged passages of those same current observations by their stored lexical
vector (`project_document_extraction_passages_search_vector`, `9d4e1b6a2c70`).
Nothing here writes.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import date
from typing import Any, Final, cast

from sqlalchemy import (
    ColumnElement,
    Select,
    Text,
    and_,
    case,
    func,
    literal,
    literal_column,
    null,
    or_,
    select,
    true,
    tuple_,
)
from sqlalchemy import cast as sql_cast
from sqlalchemy.dialects.postgresql import aggregate_order_by as _aggregate_order_by
from sqlalchemy.engine import Connection, Row

from my_pa.contracts.ports import ProjectDocumentRegisterRepository
from my_pa.domain.project_documents.classification import Evidence
from my_pa.domain.project_documents.enrichment import ENRICHER_ID, ENRICHER_VERSION, JobState
from my_pa.domain.project_documents.enrichment_reads import (
    KIND_PRIORITY,
    FactCandidate,
    NotesRecord,
    ServedFact,
    StoredEnrichment,
)
from my_pa.domain.project_documents.mirror_sync import LocalState
from my_pa.domain.project_documents.register import NativeHit, RegisterRow, value_of
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    matching_partition_criterion,
    partition_criterion,
)
from my_pa.infrastructure.persistence.project_documents import SqlProjectDocumentStore
from my_pa.infrastructure.persistence.tables import (
    masterformat_codes,
    pdi_enrichment_chunks,
    pdi_enrichment_facts,
    pdi_enrichment_jobs,
    project_document_classification_jobs,
    project_document_classification_values,
    project_document_extraction_jobs,
    project_document_extraction_passages,
    project_document_mirror_observations,
    project_document_mirror_roots,
)

__all__ = ["SqlProjectDocumentRegister"]

observations = project_document_mirror_observations
roots = project_document_mirror_roots
jobs = project_document_extraction_jobs
classified = project_document_classification_jobs
values = project_document_classification_values
passages = project_document_extraction_passages
enrichment_jobs = pdi_enrichment_jobs
facts_ = pdi_enrichment_facts
chunks_ = pdi_enrichment_chunks

#: The stored vector's configuration (revision `9d4e1b6a2c70`, the CONTENT
#: passages' `simple`): a constant, never a parameter.
_SIMPLE: Final[ColumnElement[Any]] = literal_column("'simple'::regconfig")
#: `aggregate_order_by`, typed: untyped at the declared SQLAlchemy floor (see
#: `embedding_chunks`).
aggregate_order_by = cast("Callable[..., ColumnElement[Any]]", _aggregate_order_by)
#: WP-NIX-7: the classification fields a register row serves besides the summary.
_SERVED_FIELDS: Final = ("doc_type", "csi_division", "outline")
_HEADLINE: Final = "MaxFragments=2, MaxWords=40, MinWords=12, StartSel=<<, StopSel=>>"


class SqlProjectDocumentRegister(SqlProjectDocumentStore, ProjectDocumentRegisterRepository):
    """The register and native search over one connection, partitioned per call."""

    def __init__(self, connection: Connection) -> None:
        super().__init__(connection)

    # --- shared ---------------------------------------------------------------

    def _current(self, principal_id: str, project_id: str) -> ColumnElement[bool]:
        """Observations of the project's enabled roots, in the caller's partition."""
        context = capture_context(principal_id)
        return and_(
            partition_criterion(observations, context),
            partition_criterion(roots, context),
            observations.c.project_id == project_id,
            roots.c.enabled.is_(True),
        )

    @staticmethod
    def _joined() -> Any:  # noqa: ANN401 - a SQLAlchemy join
        return observations.join(
            roots,
            and_(
                matching_partition_criterion(roots, observations),
                roots.c.project_id == observations.c.project_id,
                roots.c.drive_id == observations.c.drive_id,
            ),
        )

    def _newest_job(self, principal_id: str) -> Any:  # noqa: ANN401
        """LATERAL: the newest extraction job of the observation's bytes."""
        return (
            select(
                jobs.c.extractor_id,
                jobs.c.extractor_version,
                jobs.c.status,
                jobs.c.reason,
                jobs.c.coverage,
                jobs.c.pages,
                jobs.c.ocr_pages,
                jobs.c.chars,
                jobs.c.truncated,
                jobs.c.gaps,
                jobs.c.passages,
                jobs.c.staged_attempt,
            )
            .where(
                partition_criterion(jobs, capture_context(principal_id)),
                jobs.c.project_id == observations.c.project_id,
                jobs.c.sha256 == observations.c.sha256,
            )
            .order_by(jobs.c.updated_at.desc(), jobs.c.extractor_version.desc())
            .limit(1)
            .lateral("ej")
        )

    def _newest_classification(self, principal_id: str, ej: Any) -> Any:  # noqa: ANN401
        """LATERAL: the newest classification job of that extraction."""
        return (
            select(
                classified.c.classifier_id,
                classified.c.classifier_version,
                classified.c.status,
                classified.c.classification_status,
                classified.c.content_basis,
                classified.c.model_state,
                classified.c.model_name,
            )
            .where(
                partition_criterion(classified, capture_context(principal_id)),
                classified.c.project_id == observations.c.project_id,
                classified.c.sha256 == observations.c.sha256,
                classified.c.extractor_id == ej.c.extractor_id,
                classified.c.extractor_version == ej.c.extractor_version,
            )
            .order_by(classified.c.updated_at.desc(), classified.c.classifier_version.desc())
            .limit(1)
            .lateral("cj")
        )

    def _value(self, principal_id: str, ej: Any, cj: Any, field: str) -> Any:  # noqa: ANN401
        """Scalar: the first value of one field of that classification."""
        return (
            select(values.c.value)
            .where(
                partition_criterion(values, capture_context(principal_id)),
                values.c.project_id == observations.c.project_id,
                values.c.sha256 == observations.c.sha256,
                values.c.extractor_id == ej.c.extractor_id,
                values.c.extractor_version == ej.c.extractor_version,
                values.c.classifier_id == cj.c.classifier_id,
                values.c.classifier_version == cj.c.classifier_version,
                values.c.field == field,
            )
            .order_by(values.c.ordinal)
            .limit(1)
            .scalar_subquery()
        )

    def _served(self, principal_id: str, ej: Any, cj: Any) -> Any:  # noqa: ANN401
        """Scalar: the served fields' values of that classification, in stored order.

        WP-NIX-7: every type and CSI value (0..N, content and path alike, for
        `domain.project_documents.classification.ranked`) and the outline.
        """
        row = func.jsonb_build_object(
            "field",
            values.c.field,
            "value",
            values.c.value,
            "qualifier",
            values.c.qualifier,
            "method",
            values.c.method,
            "confidence",
            values.c.confidence,
            "label",
            values.c.label,
            "uncertainty",
            values.c.uncertainty,
            "evidence",
            values.c.evidence,
            "rule_id",
            values.c.rule_id,
            "rule_version",
            values.c.rule_version,
            "prompt_version",
            values.c.prompt_version,
            "model_name",
            values.c.model_name,
        )
        return (
            select(func.jsonb_agg(aggregate_order_by(row, values.c.ordinal)))
            .where(
                partition_criterion(values, capture_context(principal_id)),
                values.c.project_id == observations.c.project_id,
                values.c.sha256 == observations.c.sha256,
                values.c.extractor_id == ej.c.extractor_id,
                values.c.extractor_version == ej.c.extractor_version,
                values.c.classifier_id == cj.c.classifier_id,
                values.c.classifier_version == cj.c.classifier_version,
                values.c.field.in_(_SERVED_FIELDS),
            )
            .scalar_subquery()
        )

    def _csi_titles(self, principal_id: str, ej: Any, cj: Any) -> Any:  # noqa: ANN401
        """Scalar: the loaded catalog's title of each CSI code that classification holds."""
        codes = select(values.c.value).where(
            partition_criterion(values, capture_context(principal_id)),
            values.c.project_id == observations.c.project_id,
            values.c.sha256 == observations.c.sha256,
            values.c.extractor_id == ej.c.extractor_id,
            values.c.extractor_version == ej.c.extractor_version,
            values.c.classifier_id == cj.c.classifier_id,
            values.c.classifier_version == cj.c.classifier_version,
            values.c.field == "csi_division",
        )
        return (
            select(func.jsonb_object_agg(masterformat_codes.c.code, masterformat_codes.c.title))
            .where(masterformat_codes.c.code.in_(codes))
            .scalar_subquery()
        )

    # --- the register ---------------------------------------------------------

    def _enrichment(self, principal_id: str, ej: Any) -> Any:  # noqa: ANN401
        """LATERAL (EIX-2): the current enricher's job of that extraction, if any."""
        context = capture_context(principal_id)
        mine = partition_criterion(facts_, context)
        same = and_(
            mine,
            facts_.c.project_id == enrichment_jobs.c.project_id,
            facts_.c.sha256 == enrichment_jobs.c.sha256,
            facts_.c.extractor_id == enrichment_jobs.c.extractor_id,
            facts_.c.extractor_version == enrichment_jobs.c.extractor_version,
            facts_.c.enricher_id == enrichment_jobs.c.enricher_id,
            facts_.c.enricher_version == enrichment_jobs.c.enricher_version,
        )
        return (
            select(
                enrichment_jobs.c.status,
                enrichment_jobs.c.input_marker,
                enrichment_jobs.c.tier,
                enrichment_jobs.c.complete,
                enrichment_jobs.c.chars_total,
                enrichment_jobs.c.chars_read,
                enrichment_jobs.c.passages_total,
                enrichment_jobs.c.passages_read,
                enrichment_jobs.c.sections_total,
                enrichment_jobs.c.sections_read,
                enrichment_jobs.c.chunks_total,
                enrichment_jobs.c.chunks_done,
                enrichment_jobs.c.chunks_failed,
                enrichment_jobs.c.summary_text,
                enrichment_jobs.c.summary_scope,
                enrichment_jobs.c.summary_evidence,
                enrichment_jobs.c.topics,
                enrichment_jobs.c.model_name,
                enrichment_jobs.c.prompt_version,
                func.coalesce(enrichment_jobs.c.enriched_at, enrichment_jobs.c.finished_at).label(
                    "generated_at"
                ),
                select(func.count())
                .select_from(facts_)
                .where(same)
                .scalar_subquery()
                .label("fact_count"),
                select(func.count(func.distinct(facts_.c.conflict_group)))
                .select_from(facts_)
                .where(same, facts_.c.conflict_group.is_not(None))
                .scalar_subquery()
                .label("conflict_count"),
            )
            .where(
                partition_criterion(enrichment_jobs, context),
                enrichment_jobs.c.project_id == observations.c.project_id,
                enrichment_jobs.c.sha256 == observations.c.sha256,
                enrichment_jobs.c.extractor_id == ej.c.extractor_id,
                enrichment_jobs.c.extractor_version == ej.c.extractor_version,
                enrichment_jobs.c.enricher_id == ENRICHER_ID,
                enrichment_jobs.c.enricher_version == ENRICHER_VERSION,
            )
            .lateral("en")
        )

    def register_rows(
        self,
        principal_id: str,
        project_id: str,
        *,
        drive_id: str | None,
        path_prefix: str | None,
        after: tuple[str, str] | None,
        limit: int,
        files: Sequence[tuple[str, str]] | None = None,
    ) -> list[RegisterRow]:
        """One keyset page of register rows ordered by (drive, path).

        `files` (EIX-2): only these (drive, path) observations, for a corpus
        search page or one document. Each row carries the current enricher's
        job of its newest extraction and that extraction's current input
        marker (`None` unless the observation is hashed), so a read can tell a
        current enrichment from a stale one (`enrichment_reads.served_status`).
        """
        ej = self._newest_job(principal_id)
        cj = self._newest_classification(principal_id, ej)
        en = self._enrichment(principal_id, ej)
        statement: Select[Any] = (
            select(
                observations.c.drive_id,
                roots.c.root_kind,
                roots.c.library_name,
                roots.c.workspace_id,
                observations.c.path,
                observations.c.size,
                observations.c.version,
                observations.c.sha256,
                observations.c.state,
                observations.c.reason,
                observations.c.version_seen_at,
                ej.c.extractor_id,
                ej.c.status.label("extraction_status"),
                ej.c.reason.label("extraction_reason"),
                ej.c.coverage,
                ej.c.pages,
                ej.c.ocr_pages,
                ej.c.chars,
                ej.c.truncated,
                ej.c.gaps,
                cj.c.status.label("classification_state"),
                cj.c.classification_status,
                cj.c.content_basis,
                cj.c.model_state,
                cj.c.model_name,
                self._served(principal_id, ej, cj).label("served"),
                self._csi_titles(principal_id, ej, cj).label("csi_titles"),
                self._value(principal_id, ej, cj, "summary").label("summary"),
                ej.c.extractor_version,
                case(
                    (observations.c.state == LocalState.HASHED.value, _marker(ej)),
                    else_=null(),
                ).label("current_marker"),
                en.c.status.label("en_status"),
                en.c.input_marker.label("en_marker"),
                en.c.tier.label("en_tier"),
                en.c.complete.label("en_complete"),
                en.c.chars_total.label("en_chars_total"),
                en.c.chars_read.label("en_chars_read"),
                en.c.passages_total.label("en_passages_total"),
                en.c.passages_read.label("en_passages_read"),
                en.c.sections_total.label("en_sections_total"),
                en.c.sections_read.label("en_sections_read"),
                en.c.chunks_total.label("en_chunks_total"),
                en.c.chunks_done.label("en_chunks_done"),
                en.c.chunks_failed.label("en_chunks_failed"),
                en.c.summary_text.label("en_summary"),
                en.c.summary_scope.label("en_scope"),
                en.c.summary_evidence.label("en_evidence"),
                en.c.topics.label("en_topics"),
                en.c.model_name.label("en_model"),
                en.c.prompt_version.label("en_prompt"),
                en.c.generated_at.label("en_generated_at"),
                en.c.fact_count.label("en_fact_count"),
                en.c.conflict_count.label("en_conflict_count"),
            )
            .select_from(
                self._joined().outerjoin(ej, true()).outerjoin(cj, true()).outerjoin(en, true())
            )
            .where(self._current(principal_id, project_id))
        )
        if files is not None:
            if not files:
                return []
            statement = statement.where(
                tuple_(observations.c.drive_id, observations.c.path).in_(list(files))
            )
        if drive_id is not None:
            statement = statement.where(observations.c.drive_id == drive_id)
        if path_prefix:
            statement = statement.where(func.starts_with(observations.c.path, literal(path_prefix)))
        if after is not None:
            statement = statement.where(
                tuple_(observations.c.drive_id, observations.c.path)
                > tuple_(literal(after[0]), literal(after[1]))
            )
        rows = self._connection.execute(
            statement.order_by(observations.c.drive_id, observations.c.path).limit(limit)
        ).all()
        return [_row(row) for row in rows]

    def method_inputs(
        self, principal_id: str, project_id: str
    ) -> list[tuple[str, str, str | None, str | None, str | None, str | None]]:
        """Per observation: (drive, observation state, extraction status, classification
        state, classification status, model state) -- the method's inputs only."""
        ej = self._newest_job(principal_id)
        cj = self._newest_classification(principal_id, ej)
        rows = self._connection.execute(
            select(
                observations.c.drive_id,
                observations.c.state,
                ej.c.status,
                cj.c.status.label("cstate"),
                cj.c.classification_status,
                cj.c.model_state,
            )
            .select_from(self._joined().outerjoin(ej, true()).outerjoin(cj, true()))
            .where(self._current(principal_id, project_id))
        ).all()
        return [(r[0], r[1], r[2], r[3], r[4], r[5]) for r in rows]

    def project_roots(self, principal_id: str, project_id: str) -> list[Row[Any]]:
        """The project's roots (enabled or not): drive, kind, name, workspace, directory."""
        return list(
            self._connection.execute(
                select(
                    roots.c.drive_id,
                    roots.c.root_kind,
                    roots.c.library_name,
                    roots.c.workspace_id,
                    roots.c.mirror_root,
                    roots.c.library_subroot,
                    roots.c.enabled,
                )
                .where(self._mine(roots, principal_id, project_id))
                .order_by(roots.c.drive_id)
            ).all()
        )

    # --- native search ----------------------------------------------------------

    def native_search(
        self,
        principal_id: str,
        project_id: str,
        *,
        query: str,
        drive_id: str | None,
        path_prefix: str | None,
        offset: int,
        limit: int,
    ) -> list[NativeHit]:
        """Ranked staged passages of the project's current observed files.

        The matches come first from a `MATERIALIZED` CTE over the passages alone,
        through the GIN index on the stored vector (revision `9d4e1b6a2c70`), as
        the CONTENT search does. A match is then kept only when its job is the
        newest of a current observation's bytes in an enabled root, so a stale
        version, another project's bytes or a disabled root never match.
        """
        context = capture_context(principal_id)
        tsquery = func.websearch_to_tsquery(_SIMPLE, literal(query))
        matched = (
            select(
                passages.c.sha256,
                passages.c.extractor_id,
                passages.c.extractor_version,
                passages.c.ordinal,
                passages.c.locator,
                passages.c.text,
                func.ts_rank_cd(passages.c.search_vector, tsquery).label("rank"),
            )
            .where(
                partition_criterion(passages, context),
                passages.c.project_id == project_id,
                passages.c.search_vector.op("@@")(tsquery),
            )
            .cte("nix_matched_passages")
            .prefix_with("MATERIALIZED")
        )
        ej = self._newest_job(principal_id)
        statement = (
            select(
                observations.c.drive_id,
                roots.c.library_name,
                roots.c.root_kind,
                roots.c.workspace_id,
                observations.c.path,
                observations.c.version,
                observations.c.sha256,
                matched.c.extractor_id,
                matched.c.ordinal,
                matched.c.locator,
                func.ts_headline(_SIMPLE, matched.c.text, tsquery, literal(_HEADLINE)).label(
                    "excerpt"
                ),
                matched.c.rank,
            )
            .select_from(
                self._joined()
                .join(ej, true())
                .join(
                    matched,
                    and_(
                        matched.c.sha256 == observations.c.sha256,
                        matched.c.extractor_id == ej.c.extractor_id,
                        matched.c.extractor_version == ej.c.extractor_version,
                    ),
                )
            )
            .where(self._current(principal_id, project_id))
        )
        if drive_id is not None:
            statement = statement.where(observations.c.drive_id == drive_id)
        if path_prefix:
            statement = statement.where(func.starts_with(observations.c.path, literal(path_prefix)))
        rows = self._connection.execute(
            statement.order_by(
                matched.c.rank.desc(),
                observations.c.drive_id,
                observations.c.path,
                matched.c.ordinal,
            )
            .offset(offset)
            .limit(limit)
        ).all()
        return [
            NativeHit(
                drive_id=row.drive_id,
                root_name=row.library_name,
                root_kind=row.root_kind,
                workspace_id=row.workspace_id,
                path=row.path,
                version=row.version,
                sha256=row.sha256,
                extractor_id=row.extractor_id,
                ordinal=row.ordinal,
                locator=row.locator,
                excerpt=row.excerpt,
                rank=float(row.rank),
            )
            for row in rows
        ]

    # --- EIX-2: enrichment reads ---------------------------------------------------

    def _job_facts(
        self, principal_id: str, project_id: str, kinds: Sequence[str] | None = None
    ) -> ColumnElement[bool]:
        """The project's facts under the current enricher, in the caller's partition;
        EIX-1b: of the served `kinds` only, when given."""
        return and_(
            self._mine(facts_, principal_id, project_id),
            facts_.c.enricher_id == ENRICHER_ID,
            facts_.c.enricher_version == ENRICHER_VERSION,
            *(() if kinds is None else (facts_.c.kind.in_(list(kinds)),)),
        )

    def top_facts(
        self,
        principal_id: str,
        project_id: str,
        keys: Sequence[tuple[str, str, str]],
        per_key: int,
        *,
        kinds: Sequence[str] | None = None,
    ) -> dict[tuple[str, str, str], list[ServedFact]]:
        """Per (sha256, extractor id, version): its first `per_key` facts by kind
        priority (`enrichment_reads.KIND_PRIORITY`), then stored order."""
        if not keys:
            return {}
        priority = case(
            *(
                (facts_.c.kind == kind.value, literal(rank))
                for rank, kind in enumerate(KIND_PRIORITY)
            ),
            else_=literal(len(KIND_PRIORITY)),
        )
        ranked = (
            select(
                facts_,
                func.row_number()
                .over(
                    partition_by=(
                        facts_.c.sha256,
                        facts_.c.extractor_id,
                        facts_.c.extractor_version,
                    ),
                    order_by=(priority, facts_.c.ordinal),
                )
                .label("place"),
            )
            .where(
                self._job_facts(principal_id, project_id, kinds),
                tuple_(facts_.c.sha256, facts_.c.extractor_id, facts_.c.extractor_version).in_(
                    list(keys)
                ),
            )
            .subquery("ranked_facts")
        )
        rows = self._connection.execute(
            select(ranked)
            .where(ranked.c.place <= per_key)
            .order_by(
                ranked.c.sha256, ranked.c.extractor_id, ranked.c.extractor_version, ranked.c.place
            )
        ).all()
        found: dict[tuple[str, str, str], list[ServedFact]] = {}
        for row in rows:
            found.setdefault((row.sha256, row.extractor_id, row.extractor_version), []).append(
                _fact(row)
            )
        return found

    def facts_mentioning(
        self,
        principal_id: str,
        project_id: str,
        keys: Sequence[tuple[str, str, str]],
        terms: Sequence[str],
        limit: int,
        *,
        kinds: Sequence[str] | None = None,
    ) -> dict[tuple[str, str, str], list[ServedFact]]:
        """Per key: the facts whose subject, value, condition or evidence mentions any
        of `terms` (a coarse filter; `enrichment_reads.match_strength` decides)."""
        if not keys or not terms:
            return {}
        rows = self._connection.execute(
            select(facts_)
            .where(
                self._job_facts(principal_id, project_id, kinds),
                tuple_(facts_.c.sha256, facts_.c.extractor_id, facts_.c.extractor_version).in_(
                    list(keys)
                ),
                or_(*(_haystack().icontains(term, autoescape=True) for term in terms)),
            )
            .order_by(
                facts_.c.sha256, facts_.c.extractor_id, facts_.c.extractor_version, facts_.c.ordinal
            )
            .limit(limit)
        ).all()
        found: dict[tuple[str, str, str], list[ServedFact]] = {}
        for row in rows:
            found.setdefault((row.sha256, row.extractor_id, row.extractor_version), []).append(
                _fact(row)
            )
        return found

    def fact_candidates(
        self,
        principal_id: str,
        project_id: str,
        *,
        drive_id: str | None,
        path_prefix: str | None,
        kind: str | None,
        date_from: date | None,
        date_to: date | None,
        required: Sequence[Sequence[str]],
        limit: int,
        kinds: Sequence[str] | None = None,
        extractor_ids: Sequence[str] | None = None,
    ) -> list[FactCandidate]:
        """The facts of the project's **current** enrichments, newest observation first.

        A fact is a candidate only when its job is the current enricher's job of
        the newest extraction of a hashed, current observation in an enabled root,
        and its input marker is that extraction's current one: a stale enrichment
        never answers. `required`: per query group, its tokens; a fact mentions
        at least one token of every group (a coarse filter, ranked in the domain).
        """
        ej = self._newest_job(principal_id)
        statement = (
            select(
                observations.c.drive_id,
                roots.c.library_name,
                roots.c.root_kind,
                roots.c.workspace_id,
                observations.c.path,
                observations.c.version,
                observations.c.sha256,
                observations.c.version_seen_at,
                ej.c.extractor_id,
                ej.c.extractor_version,
                enrichment_jobs.c.status.label("en_status"),
                enrichment_jobs.c.summary_scope,
                enrichment_jobs.c.complete,
                facts_,
            )
            .select_from(
                self._joined()
                .join(ej, true())
                .join(
                    enrichment_jobs,
                    and_(
                        matching_partition_criterion(enrichment_jobs, observations),
                        enrichment_jobs.c.project_id == observations.c.project_id,
                        enrichment_jobs.c.sha256 == observations.c.sha256,
                        enrichment_jobs.c.extractor_id == ej.c.extractor_id,
                        enrichment_jobs.c.extractor_version == ej.c.extractor_version,
                        enrichment_jobs.c.enricher_id == ENRICHER_ID,
                        enrichment_jobs.c.enricher_version == ENRICHER_VERSION,
                        enrichment_jobs.c.input_marker == _marker(ej),
                        # A failed job serves no content (`enrichment_reads.serves_content`).
                        enrichment_jobs.c.status != JobState.FAILED.value,
                    ),
                )
                .join(
                    facts_,
                    and_(
                        matching_partition_criterion(facts_, enrichment_jobs),
                        facts_.c.project_id == enrichment_jobs.c.project_id,
                        facts_.c.sha256 == enrichment_jobs.c.sha256,
                        facts_.c.extractor_id == enrichment_jobs.c.extractor_id,
                        facts_.c.extractor_version == enrichment_jobs.c.extractor_version,
                        facts_.c.enricher_id == enrichment_jobs.c.enricher_id,
                        facts_.c.enricher_version == enrichment_jobs.c.enricher_version,
                    ),
                )
            )
            .where(
                self._current(principal_id, project_id),
                observations.c.state == LocalState.HASHED.value,
            )
        )
        if drive_id is not None:
            statement = statement.where(observations.c.drive_id == drive_id)
        if path_prefix:
            statement = statement.where(func.starts_with(observations.c.path, literal(path_prefix)))
        if kind is not None:
            statement = statement.where(facts_.c.kind == kind)
        if kinds is not None:
            # EIX-1b F: only the served kinds of the served families' documents.
            statement = statement.where(facts_.c.kind.in_(list(kinds)))
        if extractor_ids is not None:
            statement = statement.where(facts_.c.extractor_id.in_(list(extractor_ids)))
        if date_from is not None:
            statement = statement.where(facts_.c.date >= date_from)
        if date_to is not None:
            statement = statement.where(facts_.c.date <= date_to)
        for tokens in required:
            statement = statement.where(
                or_(*(_haystack().icontains(token, autoescape=True) for token in tokens))
            )
        rows = self._connection.execute(
            statement.order_by(
                observations.c.version_seen_at.desc(),
                observations.c.drive_id,
                observations.c.path,
                facts_.c.ordinal,
            ).limit(limit)
        ).all()
        return [
            FactCandidate(
                drive_id=row.drive_id,
                root_name=row.library_name,
                root_kind=row.root_kind,
                workspace_id=row.workspace_id,
                path=row.path,
                version=row.version,
                sha256=row.sha256,
                observed_at=row.version_seen_at,
                extractor_id=row.extractor_id,
                extractor_version=row.extractor_version,
                enrichment_status=row.en_status,
                summary_scope=row.summary_scope,
                complete=bool(row.complete),
                fact=_fact(row),
            )
            for row in rows
        ]

    def enrichment_generation(self, principal_id: str, project_id: str) -> str:
        """A token that changes whenever the served content of the project's enrichment
        jobs changes (a job added or dropped, its facts, summary or input), never on a
        claim, a release or a lease (`content_at`)."""
        row = self._connection.execute(
            select(func.count(), func.max(enrichment_jobs.c.content_at)).where(
                self._mine(enrichment_jobs, principal_id, project_id),
                enrichment_jobs.c.enricher_id == ENRICHER_ID,
                enrichment_jobs.c.enricher_version == ENRICHER_VERSION,
            )
        ).one()
        newest = row[1].isoformat() if row[1] is not None else ""
        return f"{int(row[0])}:{newest}"

    def document_facts(
        self,
        principal_id: str,
        project_id: str,
        key: tuple[str, str, str],
        *,
        after: int | None,
        limit: int,
        kinds: Sequence[str] | None = None,
    ) -> list[ServedFact]:
        """One page of a job's facts in stored order, after ordinal `after`."""
        statement = select(facts_).where(
            self._job_facts(principal_id, project_id, kinds),
            facts_.c.sha256 == key[0],
            facts_.c.extractor_id == key[1],
            facts_.c.extractor_version == key[2],
        )
        if after is not None:
            statement = statement.where(facts_.c.ordinal > after)
        rows = self._connection.execute(statement.order_by(facts_.c.ordinal).limit(limit)).all()
        return [_fact(row) for row in rows]

    def conflicting_facts(
        self,
        principal_id: str,
        project_id: str,
        key: tuple[str, str, str],
        *,
        kinds: Sequence[str] | None = None,
    ) -> list[ServedFact]:
        """Every fact of a job that shares a conflict group, in stored order."""
        rows = self._connection.execute(
            select(facts_)
            .where(
                self._job_facts(principal_id, project_id, kinds),
                facts_.c.sha256 == key[0],
                facts_.c.extractor_id == key[1],
                facts_.c.extractor_version == key[2],
                facts_.c.conflict_group.is_not(None),
            )
            .order_by(facts_.c.ordinal)
        ).all()
        return [_fact(row) for row in rows]

    def document_notes(
        self, principal_id: str, project_id: str, key: tuple[str, str, str]
    ) -> list[NotesRecord]:
        """Every stored chunk's notes (level 1) of a job, in chunk order."""
        rows = self._connection.execute(
            select(chunks_)
            .where(
                self._mine(chunks_, principal_id, project_id),
                chunks_.c.sha256 == key[0],
                chunks_.c.extractor_id == key[1],
                chunks_.c.extractor_version == key[2],
                chunks_.c.enricher_id == ENRICHER_ID,
                chunks_.c.enricher_version == ENRICHER_VERSION,
                chunks_.c.level == 1,
            )
            .order_by(chunks_.c.chunk_index)
        ).all()
        return [
            NotesRecord(
                chunk_index=row.chunk_index,
                first_ordinal=row.first_ordinal,
                last_ordinal=row.last_ordinal,
                chars=row.chars,
                notes=row.notes_text,
                labels=tuple(str(label) for label in (row.notes_evidence or ())),
                read=bool(row.read),
            )
            for row in rows
        ]

    def passage_locators(
        self,
        principal_id: str,
        project_id: str,
        key: tuple[str, str, str],
        ordinals: Sequence[int],
    ) -> dict[int, str]:
        """The locator of each named staged passage of one extraction job."""
        if not ordinals:
            return {}
        rows = self._connection.execute(
            select(passages.c.ordinal, passages.c.locator).where(
                self._mine(passages, principal_id, project_id),
                passages.c.sha256 == key[0],
                passages.c.extractor_id == key[1],
                passages.c.extractor_version == key[2],
                passages.c.ordinal.in_(sorted(set(ordinals))),
            )
        ).all()
        return {int(row.ordinal): str(row.locator) for row in rows}


def _row(row: Row[Any]) -> RegisterRow:
    gaps: Sequence[object] = row.gaps or ()
    return RegisterRow(
        drive_id=row.drive_id,
        root_kind=row.root_kind,
        root_name=row.library_name,
        workspace_id=row.workspace_id,
        path=row.path,
        size=row.size,
        version=row.version,
        sha256=row.sha256,
        observation_state=row.state,
        observation_reason=row.reason,
        extractor_id=row.extractor_id,
        extraction_status=row.extraction_status,
        extraction_reason=row.extraction_reason,
        coverage=row.coverage,
        pages=row.pages,
        ocr_pages=row.ocr_pages,
        chars=row.chars,
        truncated=row.truncated,
        gaps=tuple(str(gap) for gap in gaps),
        classification_state=row.classification_state,
        classification_status=row.classification_status,
        model_state=row.model_state,
        model_name=row.model_name,
        content_basis=row.content_basis,
        values=tuple(value_of(item) for item in (row.served or ()) if isinstance(item, dict)),
        csi_titles={str(code): str(title) for code, title in (row.csi_titles or {}).items()},
        summary=row.summary,
        observed_at=row.version_seen_at.isoformat() if row.version_seen_at else None,
        enrichment=_stored(row),
        enrichment_key=None
        if row.extractor_id is None or row.sha256 is None
        else (row.sha256, row.extractor_id, row.extractor_version),
        observed=row.version_seen_at,
    )


def _stored(row: Row[Any]) -> StoredEnrichment | None:
    """EIX-2: the row's enrichment job, if one is stored for its newest extraction."""
    if row.en_status is None:
        return None
    evidence: Sequence[object] = row.en_evidence or ()
    topics: Sequence[object] = row.en_topics or ()
    return StoredEnrichment(
        status=row.en_status,
        input_marker=row.en_marker,
        current_marker=row.current_marker,
        tier=row.en_tier,
        complete=bool(row.en_complete),
        chars_total=int(row.en_chars_total),
        chars_read=int(row.en_chars_read),
        passages_total=int(row.en_passages_total),
        passages_read=int(row.en_passages_read),
        sections_total=int(row.en_sections_total),
        sections_read=int(row.en_sections_read),
        chunks_total=int(row.en_chunks_total),
        chunks_done=int(row.en_chunks_done),
        chunks_failed=int(row.en_chunks_failed),
        summary_text=row.en_summary,
        summary_scope=row.en_scope,
        summary_evidence=tuple(item for item in evidence if isinstance(item, dict)),
        topics=tuple(str(topic) for topic in topics),
        model_name=row.en_model,
        prompt_version=row.en_prompt,
        generated_at=row.en_generated_at,
        fact_count=int(row.en_fact_count or 0),
        conflict_count=int(row.en_conflict_count or 0),
    )


def _marker(ej: Any) -> ColumnElement[str]:  # noqa: ANN401
    """`classification.input_marker` of the newest extraction job, in SQL (as
    `project_document_classification._marker_sql` builds it for its own join)."""
    basis = case(
        (ej.c.status == "unsupported", literal("unsupported")),
        (ej.c.passages > 0, literal("content")),
        else_=literal("no_content"),
    )
    return basis + literal(":") + sql_cast(func.coalesce(ej.c.staged_attempt, 0), Text)


#: A thousands separator between digits (`enrichment_reads.number_form`'s rule).
_THOUSANDS_SQL: Final = "([0-9])[,'\u00a0\u202f\u2009](?=[0-9]{3}(?![0-9]))"


def _haystack() -> ColumnElement[str]:
    """A fact's searchable text: subject, value, condition and evidence (quotes), then
    the same with thousands separators dropped, so `1250000` finds `$1,250,000`."""
    text = func.concat_ws(
        " ", facts_.c.subject, facts_.c.value, facts_.c.condition, sql_cast(facts_.c.evidence, Text)
    )
    return func.concat_ws(" ", text, func.regexp_replace(text, _THOUSANDS_SQL, "\\1", "g"))


def _fact(row: Row[Any]) -> ServedFact:
    evidence: Sequence[object] = row.evidence or ()
    return ServedFact(
        fact_id=row.fact_id,
        ordinal=row.ordinal,
        kind=row.kind,
        subject=row.subject,
        value=row.value,
        unit=row.unit,
        date=row.date,
        condition=row.condition,
        modality=row.modality,
        polarity=row.polarity,
        conflict_group=row.conflict_group,
        evidence=tuple(Evidence.from_json(item) for item in evidence if isinstance(item, dict)),
    )

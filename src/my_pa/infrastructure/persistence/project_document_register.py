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
from typing import Any, Final, cast

from sqlalchemy import (
    ColumnElement,
    Select,
    and_,
    func,
    literal,
    literal_column,
    select,
    true,
    tuple_,
)
from sqlalchemy.dialects.postgresql import aggregate_order_by as _aggregate_order_by
from sqlalchemy.engine import Connection, Row

from my_pa.contracts.ports import ProjectDocumentRegisterRepository
from my_pa.domain.project_documents.register import NativeHit, RegisterRow, value_of
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    matching_partition_criterion,
    partition_criterion,
)
from my_pa.infrastructure.persistence.project_documents import SqlProjectDocumentStore
from my_pa.infrastructure.persistence.tables import (
    masterformat_codes,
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

    def register_rows(
        self,
        principal_id: str,
        project_id: str,
        *,
        drive_id: str | None,
        path_prefix: str | None,
        after: tuple[str, str] | None,
        limit: int,
    ) -> list[RegisterRow]:
        """One keyset page of register rows ordered by (drive, path)."""
        ej = self._newest_job(principal_id)
        cj = self._newest_classification(principal_id, ej)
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
            )
            .select_from(self._joined().outerjoin(ej, true()).outerjoin(cj, true()))
            .where(self._current(principal_id, project_id))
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
    )

"""Persistence of native document classification (WP-PDI-11).

Revision 8e4b2d7c1f35. Two classes:

* `SqlProjectDocumentClassificationStore` -- the queue the classification pass
  (`application.project_document_classification`) composes. It reads WP-PDI-10's
  extraction jobs and staged passages and WP-PDI-9's stable observations (through
  `SqlProjectDocumentExtractionStore`), the project's known parties from the
  entity graph, and writes only the three `project_document_classification_*`
  tables. It never writes a legacy ENRICHMENT row, a head or the current
  projection.
* `SqlProjectDocumentClassificationReads` -- the read port the eight
  project-document reads use (`contracts.ports.ProjectDocumentClassificationRepository`):
  the eligible native record of one item's exact current version, and coverage.

**Eligibility** (`_eligible`). A native record serves an item only when: the
item is current in the active INDEX (the reads' own query-time guard); its
mirror binding is `verified` at the item's current eTag; the bound observation
still holds the bound local version and SHA-256 and is `hashed`, in an enabled
root; the extraction job of those bytes is under a current extractor profile;
the classification job is `classified` under the current classifier version;
and it was built from the extraction job's current input (`input_marker`, the
same string `domain.project_documents.classification.input_marker` builds).

Every statement is partitioned as the WP-PDI-1 catalog's are: reads and updates
through `partition_criterion` (the inherited `_mine`, or directly for the
Principal's whole queue), joins through `matching_partition_criterion`, inserts
through `principal_bound_values`.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import Text, and_, case, cast, delete, func, literal, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection, Row
from sqlalchemy.sql.elements import ColumnElement

from my_pa.contracts.ports import ProjectDocumentClassificationRepository
from my_pa.domain.project_documents.classification import (
    CLASSIFIER_ID,
    CLASSIFIER_VERSION,
    MAX_FAILURES,
    MAX_MODEL_FAILURES,
    ClassificationCoverage,
    ClassificationKey,
    ClassificationStatus,
    ClassifiedValue,
    ContentBasis,
    Evidence,
    Field,
    JobRow,
    JobState,
    KnownParty,
    Label,
    Method,
    ModelState,
    NativeRecord,
    Passage,
    StageResult,
    backoff,
)
from my_pa.domain.project_documents.csi_catalog import CsiCatalog
from my_pa.domain.project_documents.extraction import (
    EXTRACTORS,
    PAGE_PENDING_METHOD,
    JobKey,
    ObservedFile,
    route_rank,
    select_extractor,
)
from my_pa.domain.project_documents.extraction import JobRow as ExtractionJob
from my_pa.domain.project_documents.mirror import BindingStatus
from my_pa.domain.project_documents.mirror_sync import LocalState
from my_pa.domain.relationship.entity import EntityStatus, EntityType
from my_pa.infrastructure.persistence.masterformat import read_catalog
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    matching_partition_criterion,
    partition_criterion,
    principal_bound_values,
)
from my_pa.infrastructure.persistence.project_document_extraction import (
    SqlProjectDocumentExtractionStore,
)
from my_pa.infrastructure.persistence.project_document_reads import SqlProjectDocumentReads
from my_pa.infrastructure.persistence.project_documents import SqlProjectDocumentStore
from my_pa.infrastructure.persistence.tables import (
    entities,
    entity_project_participations,
    project_document_classification_attempts,
    project_document_classification_jobs,
    project_document_classification_values,
    project_document_current,
    project_document_extraction_jobs,
    project_document_extraction_passages,
    project_document_mirror_bindings,
    project_document_mirror_observations,
    project_document_mirror_roots,
    project_entity_links,
)

__all__ = [
    "CURRENT_PROFILES",
    "NoProjectDocumentClassifications",
    "SqlProjectDocumentClassificationReads",
    "SqlProjectDocumentClassificationStore",
]

jobs = project_document_classification_jobs
attempts = project_document_classification_attempts
values_ = project_document_classification_values
extraction = project_document_extraction_jobs
passages = project_document_extraction_passages
bindings = project_document_mirror_bindings
observations = project_document_mirror_observations
roots = project_document_mirror_roots
current = project_document_current

#: Every extractor's current `(id, version)`.
CURRENT_PROFILES: Final = tuple(
    sorted((extractor.extractor_id, extractor.version) for extractor in EXTRACTORS.values())
)
_BATCH: Final = 1000
_CLAIMABLE: Final = (JobState.ELIGIBLE.value, JobState.CLASSIFIED.value)
_DETERMINISTIC: Final = (Method.PATH_METADATA.value, Method.LEXICAL_RULE.value)


def _batches[T](rows: Sequence[T]) -> list[Sequence[T]]:
    return [rows[start : start + _BATCH] for start in range(0, len(rows), _BATCH)]


def _key_of(row: Row[Any]) -> ClassificationKey:
    mapping = row._mapping
    return (
        mapping["project_id"],
        mapping["sha256"],
        mapping["extractor_id"],
        mapping["extractor_version"],
        mapping["classifier_id"],
        mapping["classifier_version"],
    )


def _marker_sql() -> ColumnElement[str]:
    """`domain...classification.input_marker` of the joined extraction job, in SQL."""
    basis = case(
        (extraction.c.status == "unsupported", literal("unsupported")),
        (extraction.c.passages > 0, literal("content")),
        else_=literal("no_content"),
    )
    return basis + literal(":") + cast(func.coalesce(extraction.c.staged_attempt, 0), Text)


def _job_row(row: Row[Any]) -> JobRow:
    mapping = row._mapping
    basis = mapping["content_basis"]
    state = mapping["model_state"]
    return JobRow(
        key=_key_of(row),
        status=JobState(mapping["status"]),
        input_marker=mapping["input_marker"],
        attempts=mapping["attempts"],
        failures=mapping["failures"],
        next_attempt_at=mapping["next_attempt_at"],
        content_basis=None if basis is None else ContentBasis(basis),
        model_state=None if state is None else ModelState(state),
        model_failures=mapping["model_failures"],
        model_outages=mapping["model_outages"],
        model_next_attempt_at=mapping["model_next_attempt_at"],
        model_prompt_version=mapping["model_prompt_version"],
        model_name=mapping["model_name"],
        classification_status=(
            None
            if mapping["classification_status"] is None
            else ClassificationStatus(mapping["classification_status"])
        ),
    )


def _value_of(row: Row[Any]) -> ClassifiedValue:
    mapping = row._mapping
    raw = mapping["evidence"]
    evidence = tuple(
        Evidence.from_json(item) for item in (raw if isinstance(raw, list) else []) if item
    )
    confidence = mapping["confidence"]
    return ClassifiedValue(
        field=Field(mapping["field"]),
        value=mapping["value"],
        method=Method(mapping["method"]),
        confidence=float(confidence) if confidence is not None else 0.0,
        label=Label(mapping["label"]),
        uncertainty=mapping["uncertainty"],
        evidence=evidence,
        qualifier=mapping["qualifier"],
        rule_id=mapping["rule_id"],
        rule_version=mapping["rule_version"],
        prompt_version=mapping["prompt_version"],
        model=mapping["model_name"],
    )


class SqlProjectDocumentClassificationStore(SqlProjectDocumentStore):
    """The classification queue over one connection (one transaction), partitioned per call."""

    def __init__(self, connection: Connection) -> None:
        super().__init__(connection)
        self._extraction = SqlProjectDocumentExtractionStore(connection)

    def _all(self, principal_id: str) -> ColumnElement[bool]:
        return partition_criterion(jobs, capture_context(principal_id))

    def _job(self, principal_id: str, key: ClassificationKey) -> ColumnElement[bool]:
        project, sha, extractor, version, classifier, classifier_version = key
        return and_(
            self._mine(jobs, principal_id, project),
            jobs.c.sha256 == sha,
            jobs.c.extractor_id == extractor,
            jobs.c.extractor_version == version,
            jobs.c.classifier_id == classifier,
            jobs.c.classifier_version == classifier_version,
        )

    def _values_of(self, principal_id: str, key: ClassificationKey) -> ColumnElement[bool]:
        project, sha, extractor, version, classifier, classifier_version = key
        return and_(
            self._mine(values_, principal_id, project),
            values_.c.sha256 == sha,
            values_.c.extractor_id == extractor,
            values_.c.extractor_version == version,
            values_.c.classifier_id == classifier,
            values_.c.classifier_version == classifier_version,
        )

    # --- the inputs ---------------------------------------------------------------

    def stable_observations(self, principal_id: str) -> list[ObservedFile]:
        return self._extraction.stable_observations(principal_id)

    def extraction_jobs(self, principal_id: str) -> dict[JobKey, ExtractionJob]:
        return self._extraction.jobs(principal_id, CURRENT_PROFILES)

    def passages(self, principal_id: str, key: JobKey, max_chars: int) -> list[Passage]:
        """The staged passages of one extraction job, in order, up to `max_chars`."""
        project, sha, extractor, version = key
        running = func.sum(passages.c.char_count).over(order_by=passages.c.ordinal).label("running")
        inner = (
            select(passages.c.ordinal, passages.c.locator, passages.c.text, passages.c.char_count)
            .add_columns(running)
            .where(
                self._mine(passages, principal_id, project),
                passages.c.sha256 == sha,
                passages.c.extractor_id == extractor,
                passages.c.extractor_version == version,
                # A held page's placeholder is a marker, never text to classify
                # (WP-PDI-20d corrective 4).
                passages.c.extraction_method != PAGE_PENDING_METHOD,
            )
            .subquery("scanned")
        )
        rows = self._connection.execute(
            select(inner.c.ordinal, inner.c.locator, inner.c.text)
            .where(inner.c.running - inner.c.char_count < max_chars)
            .order_by(inner.c.ordinal)
        ).all()
        return [
            Passage(row._mapping["ordinal"], row._mapping["locator"], row._mapping["text"])
            for row in rows
        ]

    def csi_catalog(self) -> CsiCatalog | None:
        """WP-NIX-5: the most recently loaded MasterFormat edition, or `None`."""
        return read_catalog(self._connection)

    def known_parties(self, principal_id: str, project_id: str) -> list[KnownParty]:
        """Active organizations taking part in the project's bound entity, by display name.

        The participation's `project_display_name` is a project-scoped fact and is
        not read here (`test_a_project_name_is_never_a_global_identity`).
        """
        link = project_entity_links
        role = entity_project_participations
        joined = link.join(
            role,
            and_(
                matching_partition_criterion(role, link),
                role.c.project_entity_id == link.c.project_entity_id,
                role.c.state == "active",
            ),
        ).join(
            entities,
            and_(
                matching_partition_criterion(entities, role),
                entities.c.entity_id == role.c.participant_entity_id,
                entities.c.entity_type == EntityType.ORGANIZATION.value,
                entities.c.status == EntityStatus.ACTIVE.value,
            ),
        )
        rows = self._connection.execute(
            select(entities.c.entity_id, entities.c.display_name)
            .select_from(joined)
            .where(self._mine(link, principal_id, project_id), link.c.linkage_state == "bound")
            .order_by(entities.c.entity_id)
        ).all()
        found: dict[tuple[str, str], KnownParty] = {}
        for row in rows:
            mapping = row._mapping
            name = mapping["display_name"]
            if name and name.strip():
                party = KnownParty(mapping["entity_id"], name.strip())
                found.setdefault((party.entity_id, party.name.lower()), party)
        return list(found.values())

    # --- the queue ----------------------------------------------------------------

    def jobs(self, principal_id: str) -> dict[ClassificationKey, JobRow]:
        """The Principal's jobs under the current classifier version."""
        rows = self._connection.execute(
            select(jobs).where(
                self._all(principal_id),
                jobs.c.classifier_id == CLASSIFIER_ID,
                jobs.c.classifier_version == CLASSIFIER_VERSION,
            )
        ).all()
        return {_key_of(row): _job_row(row) for row in rows}

    def values(self, principal_id: str, key: ClassificationKey) -> list[ClassifiedValue]:
        rows = self._connection.execute(
            select(values_).where(self._values_of(principal_id, key)).order_by(values_.c.ordinal)
        ).all()
        return [_value_of(row) for row in rows]

    def insert_jobs(
        self, principal_id: str, new: Sequence[tuple[ClassificationKey, str]], now: datetime
    ) -> int:
        context = capture_context(principal_id)
        rows = [
            principal_bound_values(
                {
                    "project_id": key[0],
                    "sha256": key[1],
                    "extractor_id": key[2],
                    "extractor_version": key[3],
                    "classifier_id": key[4],
                    "classifier_version": key[5],
                    "status": JobState.ELIGIBLE.value,
                    "attempts": 0,
                    "failures": 0,
                    "input_marker": marker,
                    "scanned_passages": 0,
                    "scanned_chars": 0,
                    "model_attempts": 0,
                    "model_failures": 0,
                    "model_outages": 0,
                    "model_input": [],
                    "model_dropped": {},
                    "created_at": now,
                    "updated_at": now,
                },
                jobs,
                context,
            )
            for key, marker in new
        ]
        inserted = 0
        for batch in _batches(rows):
            inserted += self._connection.execute(
                pg_insert(jobs)
                .values(list(batch))
                .on_conflict_do_nothing(constraint="project_document_classification_jobs_pkey")
            ).rowcount
        return inserted

    def reset_jobs(
        self, principal_id: str, changed: Sequence[tuple[ClassificationKey, str]], now: datetime
    ) -> int:
        """The input changed (re-staged, or now unsupported): drop the values, start again.

        Only a resting job (`eligible`, `classified`, `failed`) is reset; a leased one
        is left to its pass, and the next pass sees the marker differ again.
        """
        reset = 0
        for key, marker in changed:
            row = self._connection.execute(
                update(jobs)
                .where(
                    self._job(principal_id, key),
                    jobs.c.status.in_(
                        (JobState.ELIGIBLE.value, JobState.CLASSIFIED.value, JobState.FAILED.value)
                    ),
                )
                .values(
                    status=JobState.ELIGIBLE.value,
                    input_marker=marker,
                    reason="input_changed",
                    failures=0,
                    next_attempt_at=None,
                    content_basis=None,
                    classification_status=None,
                    path_basis=None,
                    scanned_passages=0,
                    scanned_chars=0,
                    model_state=None,
                    model_failures=0,
                    model_outages=0,
                    model_next_attempt_at=None,
                    model_input=[],
                    model_dropped={},
                    classified_at=None,
                    model_at=None,
                    updated_at=now,
                )
                .returning(jobs.c.sha256)
            ).first()
            if row is not None:
                self._connection.execute(delete(values_).where(self._values_of(principal_id, key)))
                reset += 1
        return reset

    def claim(
        self,
        principal_id: str,
        keys: Sequence[ClassificationKey],
        *,
        lease_until: datetime,
        now: datetime,
    ) -> set[ClassificationKey]:
        """Lease the picked jobs (`queued`, remembering the status each was claimed from)."""
        claimed: set[ClassificationKey] = set()
        for key in keys:
            row = self._connection.execute(
                update(jobs)
                .where(self._job(principal_id, key), jobs.c.status.in_(_CLAIMABLE))
                .values(
                    status=JobState.QUEUED.value,
                    claimed_from=jobs.c.status,
                    lease_until=lease_until,
                    updated_at=now,
                )
                .returning(jobs.c.sha256)
            ).first()
            if row is not None:
                claimed.add(key)
        return claimed

    def start(
        self, principal_id: str, key: ClassificationKey, *, lease_until: datetime, now: datetime
    ) -> bool:
        return bool(
            self._connection.execute(
                update(jobs)
                .where(self._job(principal_id, key), jobs.c.status == JobState.QUEUED.value)
                .values(status=JobState.CLASSIFYING.value, lease_until=lease_until, updated_at=now)
            ).rowcount
        )

    def release(self, principal_id: str, keys: Sequence[ClassificationKey], now: datetime) -> int:
        """Return unstarted (`queued`) claims to the status they were claimed from."""
        released = 0
        for key in keys:
            released += self._connection.execute(
                update(jobs)
                .where(self._job(principal_id, key), jobs.c.status == JobState.QUEUED.value)
                .values(
                    status=func.coalesce(jobs.c.claimed_from, JobState.ELIGIBLE.value),
                    claimed_from=None,
                    lease_until=None,
                    updated_at=now,
                )
            ).rowcount
        return released

    def recover_leases(self, principal_id: str, now: datetime) -> Counter[str]:
        """Expired leases: `queued` back to its prior status; `classifying` is a counted
        failure, of the deterministic stage, or of the model stage alone when the job
        was claimed from `classified` (its classification and values stand)."""
        recovered: Counter[str] = Counter()
        recovered["lease_requeued"] += self._connection.execute(
            update(jobs)
            .where(
                self._all(principal_id),
                jobs.c.status == JobState.QUEUED.value,
                jobs.c.lease_until < now,
            )
            .values(
                status=func.coalesce(jobs.c.claimed_from, JobState.ELIGIBLE.value),
                claimed_from=None,
                lease_until=None,
                updated_at=now,
            )
        ).rowcount
        stuck = self._connection.execute(
            select(jobs)
            .where(
                self._all(principal_id),
                jobs.c.status == JobState.CLASSIFYING.value,
                jobs.c.lease_until < now,
            )
            .with_for_update()
        ).all()
        for row in stuck:
            mapping = row._mapping
            key = _key_of(row)
            prior = mapping["claimed_from"] or JobState.ELIGIBLE.value
            attempt = self._next_attempt(principal_id, key)
            if prior == JobState.CLASSIFIED.value:
                # A model-only run crashed: its deterministic classification stands.
                # The failure is the model stage's, with the model stage's backoff.
                failures = mapping["model_failures"] + 1
                given_up = failures >= MAX_MODEL_FAILURES
                self._connection.execute(
                    update(jobs)
                    .where(self._job(principal_id, key))
                    .values(
                        status=JobState.CLASSIFIED.value,
                        model_state=(
                            ModelState.EXHAUSTED.value if given_up else ModelState.RETRY.value
                        ),
                        model_attempts=mapping["model_attempts"] + 1,
                        model_failures=failures,
                        model_next_attempt_at=None if given_up else backoff(failures, now),
                        lease_until=None,
                        claimed_from=None,
                        updated_at=now,
                    )
                )
                self._attempt(
                    principal_id,
                    key,
                    attempt,
                    stage="model",
                    outcome="lease_expired",
                    reason="model_lease_expired",
                    values_kept=0,
                    started_at=min(mapping["updated_at"], now),
                    finished_at=now,
                    duration_ms=0,
                )
                recovered["lease_model_expired"] += 1
                continue
            failures = mapping["failures"] + 1
            exhausted = failures >= MAX_FAILURES
            status = JobState.FAILED.value if exhausted else prior
            reason = "retries_exhausted" if exhausted else "lease_expired"
            self._connection.execute(
                update(jobs)
                .where(self._job(principal_id, key))
                .values(
                    status=status,
                    reason=reason,
                    attempts=mapping["attempts"] + 1,
                    failures=failures,
                    next_attempt_at=None if exhausted else backoff(failures, now),
                    lease_until=None,
                    claimed_from=None,
                    updated_at=now,
                )
            )
            self._attempt(
                principal_id,
                key,
                attempt,
                stage="deterministic",
                outcome="lease_expired",
                reason=reason,
                values_kept=0,
                started_at=min(mapping["updated_at"], now),
                finished_at=now,
                duration_ms=0,
            )
            recovered["lease_retries_exhausted" if exhausted else "lease_expired"] += 1
        return recovered

    def _next_attempt(self, principal_id: str, key: ClassificationKey) -> int:
        project, sha, extractor, version, classifier, classifier_version = key
        found = self._connection.execute(
            select(func.max(attempts.c.attempt)).where(
                self._mine(attempts, principal_id, project),
                attempts.c.sha256 == sha,
                attempts.c.extractor_id == extractor,
                attempts.c.extractor_version == version,
                attempts.c.classifier_id == classifier,
                attempts.c.classifier_version == classifier_version,
            )
        ).scalar()
        return int(found or 0) + 1

    def _attempt(
        self,
        principal_id: str,
        key: ClassificationKey,
        attempt: int,
        *,
        stage: str,
        outcome: str,
        reason: str | None,
        values_kept: int,
        started_at: datetime,
        finished_at: datetime,
        duration_ms: int,
        prompt_version: str | None = None,
        model_name: str | None = None,
        passages_shown: int = 0,
        chars_shown: int = 0,
    ) -> None:
        self._connection.execute(
            attempts.insert().values(
                principal_bound_values(
                    {
                        "project_id": key[0],
                        "sha256": key[1],
                        "extractor_id": key[2],
                        "extractor_version": key[3],
                        "classifier_id": key[4],
                        "classifier_version": key[5],
                        "attempt": attempt,
                        "stage": stage,
                        "outcome": outcome,
                        "reason": reason,
                        "values_kept": values_kept,
                        "prompt_version": prompt_version,
                        "model_name": model_name,
                        "passages_shown": passages_shown,
                        "chars_shown": chars_shown,
                        "started_at": started_at,
                        "finished_at": max(finished_at, started_at),
                        "duration_ms": max(0, duration_ms),
                    },
                    attempts,
                    capture_context(principal_id),
                )
            )
        )

    def _replace(
        self,
        principal_id: str,
        key: ClassificationKey,
        methods: Sequence[str],
        new: Sequence[ClassifiedValue],
    ) -> None:
        self._connection.execute(
            delete(values_).where(
                self._values_of(principal_id, key), values_.c.method.in_(list(methods))
            )
        )
        highest = self._connection.execute(
            select(func.max(values_.c.ordinal)).where(self._values_of(principal_id, key))
        ).scalar()
        start = int(highest or 0) + 1
        context = capture_context(principal_id)
        rows = [
            principal_bound_values(
                {
                    "project_id": key[0],
                    "sha256": key[1],
                    "extractor_id": key[2],
                    "extractor_version": key[3],
                    "classifier_id": key[4],
                    "classifier_version": key[5],
                    "ordinal": start + index,
                    "field": value.field.value,
                    "value": value.value,
                    "qualifier": value.qualifier,
                    "method": value.method.value,
                    "rule_id": value.rule_id,
                    "rule_version": value.rule_version,
                    "prompt_version": value.prompt_version,
                    "model_name": value.model,
                    "confidence": Decimal(f"{value.confidence:.2f}"),
                    "label": value.label.value,
                    "uncertainty": value.uncertainty,
                    "evidence": [ref.to_json() for ref in value.evidence],
                },
                values_,
                context,
            )
            for index, value in enumerate(new)
        ]
        for batch in _batches(rows):
            self._connection.execute(values_.insert(), list(batch))

    def finish(self, principal_id: str, key: ClassificationKey, result: StageResult) -> None:
        """Record one run: values replaced by stage, the job's state, one attempt per stage."""
        row = self._connection.execute(
            select(jobs).where(self._job(principal_id, key)).with_for_update()
        ).first()
        if row is None:
            return
        mapping = row._mapping
        update_values: dict[str, object] = {
            "status": result.status.value,
            "reason": result.reason,
            "lease_until": None,
            "claimed_from": None,
            "next_attempt_at": result.next_attempt_at,
            "updated_at": result.finished_at,
        }
        attempt = self._next_attempt(principal_id, key)
        ran_deterministic = result.deterministic is not None or result.failure
        if ran_deterministic:
            failures = mapping["failures"] + (1 if result.failure else 0)
            status = result.status
            reason = result.reason
            if result.failure and failures >= MAX_FAILURES:
                status, reason = JobState.FAILED, "retries_exhausted"
                update_values["next_attempt_at"] = None
            update_values.update(
                status=status.value,
                reason=reason,
                attempts=mapping["attempts"] + 1,
                failures=failures,
            )
            if result.deterministic is not None:
                self._replace(principal_id, key, _DETERMINISTIC, result.deterministic)
                update_values.update(
                    failures=0,
                    content_basis=None if result.basis is None else result.basis.value,
                    path_basis=result.path_basis,
                    scanned_passages=result.scanned_passages,
                    scanned_chars=result.scanned_chars,
                    classified_at=result.finished_at,
                )
            self._attempt(
                principal_id,
                key,
                attempt,
                stage="deterministic",
                outcome="failed" if result.failure else "classified",
                reason=reason if result.failure else None,
                values_kept=len(result.deterministic or ()),
                started_at=result.started_at,
                finished_at=result.finished_at,
                duration_ms=result.duration_ms,
            )
            attempt += 1
        if result.classification_status is not None:
            update_values["classification_status"] = result.classification_status.value
        model = result.model
        if model is not None:
            recorded = (mapping["model_prompt_version"], mapping["model_name"])
            same = recorded == (model.prompt_version, model.model)
            failures = (mapping["model_failures"] if same else 0) + (1 if model.failure else 0)
            outages = (mapping["model_outages"] + 1) if model.outage else 0
            attempted = 1 if model.outcome is not None else 0
            update_values.update(
                model_state=model.state.value,
                model_failures=min(failures, mapping["model_attempts"] + attempted),
                model_outages=outages,
                model_attempts=mapping["model_attempts"] + attempted,
                model_next_attempt_at=model.next_attempt_at,
            )
            if model.values is not None:
                self._replace(principal_id, key, (Method.LOCAL_MODEL.value,), model.values)
            if model.outcome is not None:
                update_values.update(
                    model_prompt_version=model.prompt_version,
                    model_name=model.model,
                    model_runtime_version=model.runtime_version or None,
                    model_latency_ms=model.latency_ms,
                    model_input=[
                        {"label": s.label, "passage": s.passage, "chars": s.chars}
                        for s in model.shown
                    ],
                    model_dropped=dict(model.dropped),
                    model_at=model.finished_at,
                )
                started = model.started_at or result.started_at
                self._attempt(
                    principal_id,
                    key,
                    attempt,
                    stage="model",
                    outcome=model.outcome,
                    reason=model.reason,
                    values_kept=len(model.values or ()),
                    started_at=started,
                    finished_at=model.finished_at or result.finished_at,
                    duration_ms=model.duration_ms,
                    prompt_version=model.prompt_version,
                    model_name=model.model,
                    passages_shown=len(model.shown),
                    chars_shown=sum(s.chars for s in model.shown),
                )
        self._connection.execute(
            update(jobs).where(self._job(principal_id, key)).values(update_values)
        )

    # --- status -------------------------------------------------------------------

    def library_counts(
        self, principal_id: str, project_id: str | None, *, extended: bool = False
    ) -> list[dict[str, object]]:
        """Per library: files by classification job status and model stage.

        A file counts under the job its bytes and current extractor profile key to,
        under the current classifier version; a stably hashed file without one is
        `not_enqueued`. Ids and counts only.
        """
        queue = self.jobs(principal_id)
        libraries: dict[tuple[str, str], dict[str, Counter[str]]] = {}
        for file in self.stable_observations(principal_id):
            if project_id is not None and file.project_id != project_id:
                continue
            entry = libraries.setdefault(
                (file.project_id, file.drive_id),
                {"by_status": Counter(), "by_state": Counter(), "by_model": Counter()},
            )
            extractor, _ = select_extractor(file.path, extended=extended)
            job = queue.get(
                (
                    file.project_id,
                    file.sha256,
                    extractor.extractor_id,
                    extractor.version,
                    CLASSIFIER_ID,
                    CLASSIFIER_VERSION,
                )
            )
            if job is None:
                entry["by_status"]["not_enqueued"] += 1
                continue
            entry["by_status"][job.status.value] += 1
            if job.classification_status is not None:
                entry["by_state"][job.classification_status.value] += 1
            if job.model_state is not None:
                entry["by_model"][job.model_state.value] += 1
        return [
            {
                "project_id": project,
                "drive_id": drive,
                "by_status": dict(sorted(entry["by_status"].items())),
                "by_classification": dict(sorted(entry["by_state"].items())),
                "by_model_state": dict(sorted(entry["by_model"].items())),
            }
            for (project, drive), entry in sorted(libraries.items())
        ]


# --- the read port --------------------------------------------------------------------


class SqlProjectDocumentClassificationReads(
    SqlProjectDocumentReads, ProjectDocumentClassificationRepository
):
    """The eligible native record of an item's exact current version, and coverage."""

    def _eligible(self, principal_id: str, project_id: str) -> Any:  # noqa: ANN401
        """`current` joined to the eligible classification job (module docstring)."""
        return (
            current.join(
                bindings,
                and_(
                    matching_partition_criterion(bindings, current),
                    bindings.c.project_id == current.c.project_id,
                    bindings.c.drive_id == current.c.drive_id,
                    bindings.c.item_id == current.c.item_id,
                    bindings.c.status == BindingStatus.VERIFIED.value,
                    bindings.c.source_etag == current.c.source_etag,
                ),
            )
            .join(
                roots,
                and_(
                    matching_partition_criterion(roots, bindings),
                    roots.c.project_id == bindings.c.project_id,
                    roots.c.drive_id == bindings.c.drive_id,
                    roots.c.enabled.is_(True),
                ),
            )
            .join(
                observations,
                and_(
                    matching_partition_criterion(observations, bindings),
                    observations.c.project_id == bindings.c.project_id,
                    observations.c.drive_id == bindings.c.drive_id,
                    observations.c.path == bindings.c.mirror_path,
                    observations.c.version == bindings.c.local_version,
                    observations.c.sha256 == bindings.c.sha256,
                    observations.c.state == LocalState.HASHED.value,
                ),
            )
            .join(
                extraction,
                and_(
                    matching_partition_criterion(extraction, observations),
                    extraction.c.project_id == observations.c.project_id,
                    extraction.c.sha256 == observations.c.sha256,
                    tuple_(extraction.c.extractor_id, extraction.c.extractor_version).in_(
                        list(CURRENT_PROFILES)
                    ),
                ),
            )
            .join(
                jobs,
                and_(
                    matching_partition_criterion(jobs, extraction),
                    jobs.c.project_id == extraction.c.project_id,
                    jobs.c.sha256 == extraction.c.sha256,
                    jobs.c.extractor_id == extraction.c.extractor_id,
                    jobs.c.extractor_version == extraction.c.extractor_version,
                    jobs.c.classifier_id == CLASSIFIER_ID,
                    jobs.c.classifier_version == CLASSIFIER_VERSION,
                    jobs.c.status == JobState.CLASSIFIED.value,
                    jobs.c.input_marker == _marker_sql(),
                ),
            )
        )

    def current_classification(
        self, principal_id: str, project_id: str, drive_id: str, item_id: str
    ) -> NativeRecord | None:
        rows = self._connection.execute(
            select(jobs, bindings.c.mirror_path)
            .select_from(self._eligible(principal_id, project_id))
            .where(
                *self._current_guard(principal_id, project_id),
                current.c.drive_id == drive_id,
                current.c.item_id == item_id,
            )
            .order_by(jobs.c.extractor_id, jobs.c.extractor_version)
        ).all()
        if not rows:
            return None
        # WP-PDI-25: the job of the file's own route, never a superseded `none` one.
        row = min(rows, key=lambda r: route_rank(r._mapping["mirror_path"], _key_of(r)[2]))
        mapping = row._mapping
        key = _key_of(row)
        found = self._connection.execute(
            select(values_)
            .where(
                self._mine(values_, principal_id, project_id),
                values_.c.sha256 == key[1],
                values_.c.extractor_id == key[2],
                values_.c.extractor_version == key[3],
                values_.c.classifier_id == key[4],
                values_.c.classifier_version == key[5],
            )
            .order_by(values_.c.ordinal)
        ).all()
        return NativeRecord(
            status=ClassificationStatus(mapping["classification_status"]),
            basis=ContentBasis(mapping["content_basis"]),
            model_state=ModelState(mapping["model_state"]),
            classifier_id=key[4],
            classifier_version=key[5],
            extractor_id=key[2],
            extractor_version=key[3],
            model_prompt_version=mapping["model_prompt_version"],
            model_name=mapping["model_name"],
            bound_path=mapping["mirror_path"],
            values=tuple(_value_of(value) for value in found),
        )

    def classification_coverage(self, principal_id: str, project_id: str) -> ClassificationCoverage:
        guard = self._current_guard(principal_id, project_id)
        legacy_rows = self._connection.execute(
            select(current.c.drive_id, current.c.item_id, current.c.enrichment_join).where(*guard)
        ).all()
        native_rows = self._connection.execute(
            select(
                current.c.drive_id,
                current.c.item_id,
                bindings.c.mirror_path,
                jobs.c.extractor_id,
                jobs.c.classification_status,
                jobs.c.model_state,
            )
            .select_from(self._eligible(principal_id, project_id))
            .where(*guard)
            .order_by(current.c.drive_id, current.c.item_id, jobs.c.extractor_id)
        ).all()
        legacy = {
            (row._mapping["drive_id"], row._mapping["item_id"])
            for row in legacy_rows
            if row._mapping["enrichment_join"] is not None
        }
        native: dict[tuple[str, str], tuple[str, str]] = {}
        # WP-PDI-25: each file counts once, under its own route's job (`route_rank`).
        ranked = sorted(
            native_rows,
            key=lambda r: route_rank(r._mapping["mirror_path"], r._mapping["extractor_id"]),
        )
        for row in ranked:
            mapping = row._mapping
            native.setdefault(
                (mapping["drive_id"], mapping["item_id"]),
                (mapping["classification_status"], mapping["model_state"]),
            )
        return ClassificationCoverage(
            current_files=len(legacy_rows),
            legacy=len(legacy),
            native=len(native),
            overlap=len(legacy & set(native)),
            native_by_status=dict(sorted(Counter(s for s, _ in native.values()).items())),
            model_by_state=dict(sorted(Counter(m for _, m in native.values()).items())),
        )


class NoProjectDocumentClassifications(ProjectDocumentClassificationRepository):
    """No native classification (a unit of work without the tables, e.g. a FAST double)."""

    def current_classification(self, *args: object, **kwargs: object) -> NativeRecord | None:
        return None

    def classification_coverage(
        self, principal_id: str, project_id: str
    ) -> ClassificationCoverage | None:
        return None

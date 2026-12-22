"""Persistence of the native CONTENT writer (WP-PDI-12).

Revision 9c2e7a4d1b58. `SqlProjectDocumentContentWriterStore` is the store the
writer pass (`application.project_document_content_writer`) composes. It reads:

* the eligibility join (`candidates`): an item current in the active INDEX
  (the reads' own query-time guard, so withheld and non-current items never
  appear), its mirror binding `verified` at exactly the item's current eTag,
  the bound observation still `hashed` at the bound local version and SHA-256 in
  an enabled root, and a WP-PDI-10 extraction job of those bytes under a current
  extractor profile that holds staged passages; plus, when present, the eligible
  WP-PDI-11 classification job (`classified`, built from that staged input);
* the staged passages and classification values of one job;
* the WP-PDI-2 catalog: the active INDEX admission (the capture dependency),
  the active CONTENT head and its producer, and the valid objects this writer
  published (their introducing admission's producer is the writer's);
* bindings and current eTags of the writer's own valid objects (the policy
  recheck before promotion and the invalidation plan).

It writes only the three `project_document_content_writer_*` tables. Every
statement is partitioned as the WP-PDI-1 catalog's are: reads and updates
through `partition_criterion` (the inherited `_mine`), joins through
`matching_partition_criterion`, inserts through `principal_bound_values`.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Any, Final

from sqlalchemy import (
    BigInteger,
    ColumnElement,
    Text,
    and_,
    cast,
    delete,
    func,
    or_,
    select,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Row

from my_pa.domain.project_documents.classification import (
    CLASSIFIER_ID,
    CLASSIFIER_VERSION,
    JobState,
)
from my_pa.domain.project_documents.content_writer import (
    PRODUCER_NAME,
    BindingFact,
    Candidate,
    ClassificationValue,
    Completeness,
    DeltaOp,
    GenerationRecord,
    IndexDependency,
    ItemRecord,
    NativeObject,
    StagedText,
    WriterState,
)
from my_pa.domain.project_documents.contract import PublicationKind
from my_pa.domain.project_documents.extraction import (
    PAGE_PENDING_METHOD,
    ResumableDocument,
    route_rank,
)
from my_pa.domain.project_documents.mirror import BindingStatus
from my_pa.domain.project_documents.mirror_sync import LocalState
from my_pa.infrastructure.persistence.file_workspace import SqlFileWorkspaceRepository
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    matching_partition_criterion,
    partition_criterion,
    principal_bound_values,
)
from my_pa.infrastructure.persistence.project_document_classification import (
    CURRENT_PROFILES,
    _marker_sql,
)
from my_pa.infrastructure.persistence.project_document_extraction import resumable_documents
from my_pa.infrastructure.persistence.project_document_reads import SqlProjectDocumentReads
from my_pa.infrastructure.persistence.tables import (
    project_document_admissions,
    project_document_classification_jobs,
    project_document_classification_values,
    project_document_content_objects,
    project_document_content_passages,
    project_document_content_states,
    project_document_content_writer_generations,
    project_document_content_writer_items,
    project_document_content_writer_states,
    project_document_current,
    project_document_extraction_jobs,
    project_document_extraction_passages,
    project_document_heads,
    project_document_mirror_bindings,
    project_document_mirror_observations,
    project_document_mirror_roots,
)

__all__ = ["SqlProjectDocumentContentWriterStore"]

states = project_document_content_writer_states
items = project_document_content_writer_items
generations = project_document_content_writer_generations
current = project_document_current
bindings = project_document_mirror_bindings
observations = project_document_mirror_observations
roots = project_document_mirror_roots
extraction = project_document_extraction_jobs
passages = project_document_extraction_passages
jobs = project_document_classification_jobs
values_ = project_document_classification_values
admissions = project_document_admissions
heads = project_document_heads
objects = project_document_content_objects
object_passages = project_document_content_passages
object_states = project_document_content_states

_BATCH: Final = 500


def _epoch(column: ColumnElement[Any]) -> ColumnElement[str]:
    """A timestamp as UTC epoch microseconds text: independent of the session TimeZone."""
    return cast(cast(func.floor(func.extract("epoch", column) * 1_000_000), BigInteger), Text)


def _state(row: Row[Any]) -> WriterState:
    return WriterState(
        project_id=row.project_id,
        enabled=row.enabled,
        lease_until=row.lease_until,
        attempts=row.attempts,
        failures=row.failures,
        next_attempt_at=row.next_attempt_at,
        failure_code=row.failure_code,
        last_outcome=row.last_outcome,
        last_publication_id=row.last_publication_id,
        last_admitted_publication_id=row.last_admitted_publication_id,
    )


def _ref(raw: object) -> tuple[str, str | None, int | None, int | None] | None:
    """A passage evidence ref of a classified value (path evidence is never a ref)."""
    if not isinstance(raw, dict):
        return None
    locator = raw.get("locator")
    if not isinstance(locator, str) or raw.get("passage") is None:
        return None
    quote = raw.get("quote")
    start, end = raw.get("start"), raw.get("end")
    return (
        locator,
        quote if isinstance(quote, str) else None,
        start if type(start) is int else None,
        end if type(end) is int else None,
    )


def _rank(row: Row[Any]) -> int:
    return route_rank(row.mirror_path, row.extractor_id)


class SqlProjectDocumentContentWriterStore(SqlProjectDocumentReads):
    """The writer's reads and records over one connection (module docstring)."""

    # --- the writer claim and its pass state ---------------------------------------

    def writer_state(self, principal_id: str, project_id: str) -> WriterState | None:
        row = self._connection.execute(
            select(states).where(self._mine(states, principal_id, project_id))
        ).first()
        return None if row is None else _state(row)

    def writer_states(self, principal_id: str) -> list[WriterState]:
        """Every claimed project of the Principal (enabled or not), in project order."""
        rows = self._connection.execute(
            select(states)
            .where(partition_criterion(states, capture_context(principal_id)))
            .order_by(states.c.project_id)
        ).all()
        return [_state(row) for row in rows]

    def set_claim(self, principal_id: str, project_id: str, enabled: bool, now: datetime) -> None:
        values = principal_bound_values(
            {
                "project_id": project_id,
                "enabled": enabled,
                "claimed_at": now,
                "attempts": 0,
                "failures": 0,
                "updated_at": now,
            },
            states,
            capture_context(principal_id),
        )
        self._connection.execute(
            pg_insert(states)
            .values(**values)
            .on_conflict_do_update(
                index_elements=[states.c.principal_id, states.c.project_id],
                set_={
                    "enabled": enabled,
                    "updated_at": now,
                    "next_attempt_at": None,
                    "failure_code": None,
                },
            )
        )

    def begin(
        self, principal_id: str, project_id: str, *, lease_until: datetime, now: datetime
    ) -> str:
        """Take the project's pass lease: `taken`, `recovered` or `held`.

        A live lease (another pass is on this project; `finish` releases it) is
        never taken over: `held`, and nothing changes. An expired one (a pass
        that died) is taken over: `recovered`.
        """
        state = self.writer_state(principal_id, project_id)
        taken = self._connection.execute(
            update(states)
            .where(
                self._mine(states, principal_id, project_id),
                or_(states.c.lease_until.is_(None), states.c.lease_until <= now),
            )
            .values(
                lease_until=lease_until,
                attempts=states.c.attempts + 1,
                last_pass_at=now,
                updated_at=now,
            )
        ).rowcount
        if not taken:
            return "held"
        return "recovered" if state is not None and state.lease_until is not None else "taken"

    def finish(
        self,
        principal_id: str,
        project_id: str,
        *,
        outcome: str,
        failure_code: str | None,
        next_attempt_at: datetime | None,
        now: datetime,
        published: str | None = None,
        admitted: str | None = None,
    ) -> None:
        values: dict[str, object] = {
            "lease_until": None,
            "last_outcome": outcome,
            "failure_code": failure_code,
            "next_attempt_at": next_attempt_at,
            "updated_at": now,
            "failures": (states.c.failures if failure_code is None else states.c.failures + 1),
        }
        if failure_code is None:
            values["failures"] = 0
        if published is not None:
            values["last_publication_id"] = published
        if admitted is not None:
            values["last_admitted_publication_id"] = admitted
        self._connection.execute(
            update(states).where(self._mine(states, principal_id, project_id)).values(**values)
        )

    @property
    def file_workspace(self) -> SqlFileWorkspaceRepository:
        """The files workspace rows over this connection (lock, preimage versions)."""
        return SqlFileWorkspaceRepository(self._connection)

    def mirror_roots(self, principal_id: str, project_id: str) -> list[tuple[str, str]]:
        """(workspace, mirror root) of every registered mirror root of the project."""
        rows = self._connection.execute(
            select(roots.c.workspace_id, roots.c.mirror_root)
            .where(self._mine(roots, principal_id, project_id))
            .order_by(roots.c.drive_id)
        ).all()
        return [(row.workspace_id, row.mirror_root) for row in rows]

    # --- the catalog the writer depends on --------------------------------------------

    def index_dependency(self, principal_id: str, project_id: str) -> IndexDependency | None:
        """The active INDEX generation: every candidate's capture INDEX."""
        row = self._connection.execute(
            select(admissions)
            .join(
                heads,
                and_(
                    matching_partition_criterion(heads, admissions),
                    heads.c.project_id == admissions.c.project_id,
                    heads.c.active_admission_id == admissions.c.admission_id,
                ),
            )
            .where(
                self._mine(admissions, principal_id, project_id),
                heads.c.kind == PublicationKind.INDEX.value,
            )
        ).first()
        if row is None:
            return None
        return IndexDependency(
            publication_id=row.publication_id,
            libraries=dict(row.libraries),
            source_state=row.source_state,
            source_manifest_sha256=row.source_manifest_sha256,
            source_last_sync_et=row.source_last_sync_et,
            source_observed_utc=row.source_observed_utc,
        )

    def producer_of(self, principal_id: str, project_id: str, publication_id: str) -> str | None:
        """The producer name of a stored CONTENT generation (`None` when not stored)."""
        row = self._connection.execute(
            select(admissions.c.producer).where(
                self._mine(admissions, principal_id, project_id),
                admissions.c.kind == PublicationKind.CONTENT.value,
                admissions.c.publication_id == publication_id,
            )
        ).first()
        if row is None:
            return None
        producer = row.producer
        return str(producer.get("name")) if isinstance(producer, dict) else ""

    def native_valid(self, principal_id: str, project_id: str) -> dict[str, NativeObject]:
        """The valid objects this writer published, by version key (the admitted state)."""
        rows = self._connection.execute(
            select(objects)
            .join(
                object_states,
                and_(
                    matching_partition_criterion(object_states, objects),
                    object_states.c.project_id == objects.c.project_id,
                    object_states.c.version_key == objects.c.version_key,
                ),
            )
            .join(
                admissions,
                and_(
                    matching_partition_criterion(admissions, objects),
                    admissions.c.project_id == objects.c.project_id,
                    admissions.c.admission_id == objects.c.admission_id,
                ),
            )
            .where(
                self._mine(objects, principal_id, project_id),
                object_states.c.status == "valid",
                admissions.c.producer["name"].astext == PRODUCER_NAME,
            )
            .order_by(objects.c.version_key)
        ).all()
        return {
            row.version_key: NativeObject(
                version_key=row.version_key,
                library=row.library_side,
                drive_id=row.drive_id,
                item_id=row.item_id,
                source_etag=row.source_etag,
                source_sha256=row.source_sha256,
                extraction_profile=row.extraction_profile,
                metadata_path=row.metadata_path,
                metadata_sha256=row.metadata_sha256,
            )
            for row in rows
        }

    def stored_objects(
        self, principal_id: str, project_id: str, version_keys: Iterable[str]
    ) -> dict[str, NativeObject]:
        """Objects the catalog holds (valid or not) by version key."""
        wanted = sorted(set(version_keys))
        found: dict[str, NativeObject] = {}
        for start in range(0, len(wanted), _BATCH):
            for row in self._connection.execute(
                select(objects).where(
                    self._mine(objects, principal_id, project_id),
                    objects.c.version_key.in_(wanted[start : start + _BATCH]),
                )
            ):
                found[row.version_key] = NativeObject(
                    version_key=row.version_key,
                    library=row.library_side,
                    drive_id=row.drive_id,
                    item_id=row.item_id,
                    source_etag=row.source_etag,
                    source_sha256=row.source_sha256,
                    extraction_profile=row.extraction_profile,
                    metadata_path=row.metadata_path,
                    metadata_sha256=row.metadata_sha256,
                )
        return found

    def object_completeness(
        self, principal_id: str, project_id: str, version_keys: Iterable[str]
    ) -> dict[str, Completeness]:
        """What a supersession compares, of stored objects (WP-PDI-19 `more_complete`)."""
        wanted = sorted(set(version_keys))
        found: dict[str, Completeness] = {}
        for start in range(0, len(wanted), _BATCH):
            batch = wanted[start : start + _BATCH]
            locators: dict[str, set[str]] = {key: set() for key in batch}
            for row in self._connection.execute(
                select(object_passages.c.version_key, object_passages.c.locator).where(
                    self._mine(object_passages, principal_id, project_id),
                    object_passages.c.version_key.in_(batch),
                )
            ):
                locators[row.version_key].add(row.locator)
            for row in self._connection.execute(
                select(
                    objects.c.version_key,
                    objects.c.coverage,
                    objects.c.inspected_units,
                    objects.c.passage_count,
                ).where(
                    self._mine(objects, principal_id, project_id),
                    objects.c.version_key.in_(batch),
                )
            ):
                found[row.version_key] = Completeness(
                    coverage=row.coverage,
                    inspected_units=row.inspected_units,
                    passages=row.passage_count,
                    locators=frozenset(locators[row.version_key]),
                )
        return found

    def binding_facts(
        self,
        principal_id: str,
        project_id: str,
        keys: Iterable[tuple[str, str]],
        *,
        lock: bool = False,
    ) -> dict[tuple[str, str], BindingFact]:
        """Per (drive, item): the binding now, and the eTag it is current at (guarded).

        `lock` takes the binding rows `FOR SHARE` (the promotion recheck): a
        concurrent re-binding waits until the promotion commits, and the next
        pass sees it.
        """
        wanted = sorted(set(keys))
        facts: dict[tuple[str, str], BindingFact] = {}
        for start in range(0, len(wanted), _BATCH):
            batch = wanted[start : start + _BATCH]
            current_etags = {
                (row.drive_id, row.item_id): row.source_etag
                for row in self._connection.execute(
                    select(current.c.drive_id, current.c.item_id, current.c.source_etag).where(
                        *self._current_guard(principal_id, project_id),
                        tuple_(current.c.drive_id, current.c.item_id).in_(batch),
                    )
                )
            }
            query = select(bindings).where(
                self._mine(bindings, principal_id, project_id),
                tuple_(bindings.c.drive_id, bindings.c.item_id).in_(batch),
            )
            if lock:
                query = query.with_for_update(read=True)
            bound = {(row.drive_id, row.item_id): row for row in self._connection.execute(query)}
            for key in batch:
                row = bound.get(key)
                facts[key] = BindingFact(
                    status=None if row is None else row.status,
                    etag=None if row is None else row.source_etag,
                    sha256=None if row is None else row.sha256,
                    current_etag=current_etags.get(key),
                )
        return facts

    # --- the eligibility join -------------------------------------------------------

    def resumable_documents(self, principal_id: str, project_id: str) -> list[ResumableDocument]:
        """The project's documents still being extracted over passes (WP-PDI-20b)."""
        return resumable_documents(self._connection, principal_id, CURRENT_PROFILES, project_id)

    def candidates(self, principal_id: str, project_id: str) -> list[Candidate]:
        """Current items with verified bytes and staged text (module docstring)."""
        eligible = (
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
                    extraction.c.passages > 0,
                    extraction.c.staged_attempt.is_not(None),
                    extraction.c.coverage.is_not(None),
                ),
            )
            .outerjoin(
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
        marker = func.coalesce(
            jobs.c.classifier_version
            + "|"
            + jobs.c.input_marker
            + "|"
            + func.coalesce(jobs.c.model_state, "")
            + "|"
            + func.coalesce(_epoch(jobs.c.classified_at), "")
            + "|"
            + func.coalesce(_epoch(jobs.c.model_at), ""),
            "none",
        ).label("classification_marker")
        rows = self._connection.execute(
            select(
                current.c.library_side,
                current.c.drive_id,
                current.c.item_id,
                current.c.source_etag,
                current.c.web_url,
                bindings.c.mirror_path,
                bindings.c.sha256,
                bindings.c.status.label("binding_status"),
                bindings.c.source_etag.label("binding_etag"),
                bindings.c.status_since,
                extraction.c.extractor_id,
                extraction.c.extractor_version,
                extraction.c.engine_version,
                extraction.c.coverage,
                extraction.c.inspected_units,
                extraction.c.total_units,
                extraction.c.gaps,
                extraction.c.truncated,
                extraction.c.staged_attempt,
                extraction.c.passages,
                extraction.c.chars,
                marker,
            )
            .select_from(eligible)
            .where(*self._current_guard(principal_id, project_id))
            .order_by(
                current.c.drive_id,
                current.c.item_id,
                extraction.c.extractor_id,
                extraction.c.extractor_version,
            )
        ).all()
        # WP-PDI-25: one candidate per file, from the extractor its own name selects
        # (`route_rank`) when the same bytes hold staged text of several.
        best: dict[tuple[str, str], Any] = {}
        for row in rows:
            file = (row.drive_id, row.item_id)
            held = best.get(file)
            if held is None or _rank(row) < _rank(held):
                best[file] = row
        found: list[Candidate] = []
        for row in best.values():
            gaps = row.gaps if isinstance(row.gaps, list) else []
            found.append(
                Candidate(
                    library=row.library_side,
                    drive_id=row.drive_id,
                    item_id=row.item_id,
                    source_etag=row.source_etag,
                    web_url=row.web_url or None,
                    sha256=row.sha256,
                    binding_status=row.binding_status,
                    binding_etag=row.binding_etag,
                    binding_sha256=row.sha256,
                    verified_utc=row.status_since,
                    extractor_id=row.extractor_id,
                    profile=row.extractor_version,
                    engine_version=row.engine_version,
                    coverage=row.coverage,
                    inspected_units=row.inspected_units,
                    total_units=row.total_units,
                    gaps=tuple(str(gap) for gap in gaps),
                    truncated=bool(row.truncated),
                    staged_attempt=row.staged_attempt,
                    classification_marker=row.classification_marker,
                    passages=row.passages,
                    chars=row.chars or 0,
                )
            )
        return found

    def staged_text(
        self, principal_id: str, project_id: str, candidate: Candidate
    ) -> tuple[StagedText, ...] | None:
        """The candidate's staged passages, or `None` if its job was re-staged since."""
        attempt = self._connection.execute(
            select(extraction.c.staged_attempt).where(
                self._mine(extraction, principal_id, project_id),
                extraction.c.sha256 == candidate.sha256,
                extraction.c.extractor_id == candidate.extractor_id,
                extraction.c.extractor_version == candidate.profile,
            )
        ).scalar_one_or_none()
        if attempt != candidate.staged_attempt:
            return None
        rows = self._connection.execute(
            select(passages)
            .where(
                self._mine(passages, principal_id, project_id),
                passages.c.sha256 == candidate.sha256,
                passages.c.extractor_id == candidate.extractor_id,
                passages.c.extractor_version == candidate.profile,
                # A held page's placeholder is a marker, never content (corrective 4).
                passages.c.extraction_method != PAGE_PENDING_METHOD,
            )
            .order_by(passages.c.ordinal)
        ).all()
        return tuple(
            StagedText(
                locator=row.locator,
                text=row.text,
                extraction_method=row.extraction_method,
                coverage=row.coverage,
                truncated=bool(row.truncated),
            )
            for row in rows
        )

    def classification_values(
        self, principal_id: str, project_id: str, candidate: Candidate
    ) -> list[ClassificationValue]:
        """The eligible native classification's values (none without an eligible record)."""
        if candidate.classification_marker == "none":
            return []
        rows = self._connection.execute(
            select(values_)
            .where(
                self._mine(values_, principal_id, project_id),
                values_.c.sha256 == candidate.sha256,
                values_.c.extractor_id == candidate.extractor_id,
                values_.c.extractor_version == candidate.profile,
                values_.c.classifier_id == CLASSIFIER_ID,
                values_.c.classifier_version == CLASSIFIER_VERSION,
            )
            .order_by(values_.c.ordinal)
        ).all()
        found: list[ClassificationValue] = []
        for row in rows:
            evidence = row.evidence if isinstance(row.evidence, list) else []
            refs = tuple(ref for ref in (_ref(item) for item in evidence) if ref is not None)
            found.append(
                ClassificationValue(
                    field=row.field,
                    value=row.value,
                    method=row.method,
                    confidence=float(row.confidence),
                    label=row.label,
                    qualifier=row.qualifier,
                    refs=refs,
                    model=row.model_name,
                    prompt_version=row.prompt_version,
                )
            )
        return found

    # --- build records ----------------------------------------------------------------

    def items(
        self, principal_id: str, project_id: str, build_keys: Iterable[str]
    ) -> dict[str, ItemRecord]:
        wanted = sorted(set(build_keys))
        found: dict[str, ItemRecord] = {}
        for start in range(0, len(wanted), _BATCH):
            for row in self._connection.execute(
                select(items).where(
                    self._mine(items, principal_id, project_id),
                    items.c.build_key.in_(wanted[start : start + _BATCH]),
                )
            ):
                found[row.build_key] = ItemRecord(
                    build_key=row.build_key,
                    status=row.status,
                    reason=row.reason,
                    attempts=row.attempts,
                    failures=row.failures,
                    next_attempt_at=row.next_attempt_at,
                    version_key=row.version_key,
                    verified_utc=row.verified_utc,
                    web_url=row.web_url,
                    metadata_sha256=row.metadata_sha256,
                )
        return found

    def built_sources(
        self, principal_id: str, project_id: str, version_keys: Iterable[str]
    ) -> dict[str, tuple[str, str]]:
        """`version_key -> (source sha256, extraction profile)` of objects the writer built."""
        wanted = sorted(set(version_keys))
        found: dict[str, tuple[str, str]] = {}
        for start in range(0, len(wanted), _BATCH):
            for row in self._connection.execute(
                select(items.c.version_key, items.c.sha256, items.c.extractor_version).where(
                    self._mine(items, principal_id, project_id),
                    items.c.status == "built",
                    items.c.version_key.in_(wanted[start : start + _BATCH]),
                )
            ):
                found[row.version_key] = (row.sha256, row.extractor_version)
        return found

    def recorded_object(
        self, principal_id: str, project_id: str, version_key: str
    ) -> ItemRecord | None:
        """The values a version key was first written with (a rebuild reuses them)."""
        row = self._connection.execute(
            select(items)
            .where(
                self._mine(items, principal_id, project_id),
                items.c.version_key == version_key,
                items.c.status == "built",
            )
            .order_by(items.c.created_at, items.c.build_key)
            .limit(1)
        ).first()
        if row is None:
            return None
        return ItemRecord(
            build_key=row.build_key,
            status=row.status,
            reason=row.reason,
            attempts=row.attempts,
            failures=row.failures,
            next_attempt_at=row.next_attempt_at,
            version_key=row.version_key,
            verified_utc=row.verified_utc,
            web_url=row.web_url,
            metadata_sha256=row.metadata_sha256,
        )

    def record_item(
        self,
        principal_id: str,
        project_id: str,
        candidate: Candidate,
        *,
        status: str,
        now: datetime,
        reason: str | None = None,
        next_attempt_at: datetime | None = None,
        built: dict[str, object] | None = None,
    ) -> None:
        """Upsert one build key's outcome (attempts always counted; failures when failed)."""
        failed = status == "failed"
        fields: dict[str, object] = {
            "status": status,
            "reason": reason,
            "next_attempt_at": next_attempt_at,
            "updated_at": now,
            **(built or {}),
        }
        values = principal_bound_values(
            {
                "project_id": project_id,
                "build_key": candidate.build_key,
                "library_side": candidate.library,
                "drive_id": candidate.drive_id,
                "item_id": candidate.item_id,
                "source_etag": candidate.source_etag,
                "sha256": candidate.sha256,
                "extractor_id": candidate.extractor_id,
                "extractor_version": candidate.profile,
                "attempts": 1,
                "failures": 1 if failed else 0,
                "created_at": now,
                **fields,
            },
            items,
            capture_context(principal_id),
        )
        self._connection.execute(
            pg_insert(items)
            .values(**values)
            .on_conflict_do_update(
                index_elements=[items.c.principal_id, items.c.project_id, items.c.build_key],
                set_={
                    **fields,
                    "attempts": items.c.attempts + 1,
                    "failures": items.c.failures + (1 if failed else 0),
                },
            )
        )

    def keep_item(
        self, principal_id: str, project_id: str, build_key: str, reason: str, now: datetime
    ) -> None:
        """Record that a built object was kept out of the delta (WP-PDI-19), with why."""
        self._connection.execute(
            update(items)
            .where(
                self._mine(items, principal_id, project_id),
                items.c.build_key == build_key,
                items.c.status == "built",
            )
            .values(reason=reason, updated_at=now)
        )

    def mark_published(
        self, principal_id: str, project_id: str, version_keys: Sequence[str], publication: str
    ) -> None:
        if not version_keys:
            return
        self._connection.execute(
            update(items)
            .where(
                self._mine(items, principal_id, project_id),
                items.c.version_key.in_(list(version_keys)),
                items.c.publication_id.is_(None),
            )
            .values(publication_id=publication)
        )

    def release_set_aside(
        self, principal_id: str, project_id: str, reasons: Sequence[str], keep: Sequence[str]
    ) -> None:
        """Forget `failed` records set aside for `reasons` whose build key is not in `keep`.

        WP-PDI-21: a set-aside record no current candidate is set aside for is
        history (a new eTag is a new build key); forgetting it keeps the status
        counts current. A record of any other reason is never touched.
        """
        if not reasons:
            return
        query = delete(items).where(
            self._mine(items, principal_id, project_id),
            items.c.status == "failed",
            items.c.reason.in_(list(reasons)),
        )
        if keep:
            query = query.where(items.c.build_key.not_in(list(keep)))
        self._connection.execute(query)

    # --- generations ------------------------------------------------------------------

    def generations(
        self, principal_id: str, project_id: str, states_: Sequence[str] | None = None
    ) -> list[GenerationRecord]:
        query = select(generations).where(self._mine(generations, principal_id, project_id))
        if states_ is not None:
            query = query.where(generations.c.state.in_(list(states_)))
        rows = self._connection.execute(query.order_by(generations.c.created_at)).all()
        return [
            GenerationRecord(
                publication_id=row.publication_id,
                predecessor=row.predecessor_publication_id,
                index_publication_id=row.index_publication_id,
                state=row.state,
                ops=tuple(DeltaOp.from_json(op) for op in row.ops),
                pointer_version=row.pointer_version,
            )
            for row in rows
        ]

    def generation(
        self, principal_id: str, project_id: str, publication_id: str
    ) -> GenerationRecord | None:
        found = [
            record
            for record in self.generations(principal_id, project_id)
            if record.publication_id == publication_id
        ]
        return found[0] if found else None

    def record_generation(
        self,
        principal_id: str,
        project_id: str,
        *,
        publication_id: str,
        predecessor: str | None,
        index_publication_id: str,
        ops: Sequence[DeltaOp],
        objects_count: int,
        size: int,
        envelope_sha256: str,
        now: datetime,
    ) -> None:
        """Record a staged generation (idempotent: a retried identical generation is kept)."""
        values = principal_bound_values(
            {
                "project_id": project_id,
                "publication_id": publication_id,
                "predecessor_publication_id": predecessor,
                "index_publication_id": index_publication_id,
                "state": "staged",
                "ops": [op.to_json() for op in ops],
                "rows": len(ops),
                "objects": objects_count,
                "bytes": size,
                "envelope_sha256": envelope_sha256,
                "created_at": now,
                "updated_at": now,
            },
            generations,
            capture_context(principal_id),
        )
        self._connection.execute(
            pg_insert(generations)
            .values(**values)
            .on_conflict_do_nothing(
                index_elements=[
                    generations.c.principal_id,
                    generations.c.project_id,
                    generations.c.publication_id,
                ]
            )
        )

    def set_generation_state(
        self,
        principal_id: str,
        project_id: str,
        publication_id: str,
        state: str,
        now: datetime,
        *,
        pointer_version: str | None = None,
        failure_code: str | None = None,
    ) -> None:
        values: dict[str, object] = {
            "state": state,
            "updated_at": now,
            "failure_code": failure_code,
        }
        if pointer_version is not None:
            values.update(pointer_version=pointer_version, committed_at=now)
        if state == "admitted":
            values["admitted_at"] = now
        query = update(generations).where(
            self._mine(generations, principal_id, project_id),
            generations.c.publication_id == publication_id,
        )
        if state != "refused":
            # An abandoned generation stays `refused` with its code (WP-PDI-19):
            # it is never committed, admitted or staged again.
            query = query.where(generations.c.state != "refused")
        self._connection.execute(query.values(**values))

    def drop_unreached(
        self, principal_id: str, project_id: str, publication_ids: Sequence[str]
    ) -> None:
        """Forget generation records the chain no longer reaches (never admitted ones).

        Their immutable files stay; a retry of the same generation reuses them.
        An admitted or a `refused` (abandoned, WP-PDI-19) record is never forgotten.
        """
        self._connection.execute(
            delete(generations).where(
                self._mine(generations, principal_id, project_id),
                generations.c.publication_id.in_(list(publication_ids)),
                generations.c.state.not_in(["admitted", "refused"]),
            )
        )

    # --- status -----------------------------------------------------------------------

    def writer_counts(self, principal_id: str, project_id: str) -> dict[str, object]:
        by_status = {
            f"{row.status}:{row.reason or '-'}": int(row.n)
            for row in self._connection.execute(
                select(items.c.status, items.c.reason, func.count().label("n"))
                .where(self._mine(items, principal_id, project_id))
                .group_by(items.c.status, items.c.reason)
                .order_by(items.c.status, items.c.reason)
            )
        }
        by_generation = {
            row.state: int(row.n)
            for row in self._connection.execute(
                select(generations.c.state, func.count().label("n"))
                .where(self._mine(generations, principal_id, project_id))
                .group_by(generations.c.state)
                .order_by(generations.c.state)
            )
        }
        sizes = self._connection.execute(
            select(
                func.count(items.c.version_key.distinct()),
                func.coalesce(func.sum(items.c.object_bytes), 0),
                func.coalesce(func.avg(items.c.build_ms), 0),
            ).where(self._mine(items, principal_id, project_id), items.c.status == "built")
        ).one()
        return {
            "items": by_status,
            "generations": by_generation,
            "objects": int(sizes[0]),
            "object_bytes": int(sizes[1]),
            "mean_build_ms": round(float(sizes[2]), 1),
        }

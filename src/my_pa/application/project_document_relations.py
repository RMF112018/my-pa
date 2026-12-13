"""WP-PDI-5: the document family and relation derivation pass (PDI-PLAT-10, PLAT-11).

One pass covers every registered project of the Principal with an active INDEX
head (or the one project named), each in its own transaction:

1. probe the inputs cheaply (`probe`: the selected current versions with their
   metadata and digests, the current content object versions, each native
   kind's record ids and versions, the known parties, the budgets and the
   rules version; ids and versions only, never text); a project whose probe
   digest and rules version equal its last successful pass's is `unchanged`
   and nothing but its state row is written, without reading any text
   (idempotent; `rebuild` forces);
2. otherwise read the text within the budgets (`RelationSettings`): the
   selected versions' captured passages, cut in SQL by a per-version and a
   total window and streamed (`passages`), and each native kind's records
   with a per-record character cap (`native_sources`);
3. derive, then apply: new rows inserted, changed rows refreshed (status,
   reason, evidence, confidence, basis, revision, family) and live rows no
   longer derived made `stale` (reason `no_longer_derived` or
   `rules_changed`), each only when every endpoint of the row is *settled*
   (`Completeness`: a version read with uncut passages, a native kind read
   without a cut). Nothing is ever deleted: rejected and stale rows stay as
   history.

`dry_run` derives and reports counts without writing anything. A failure in
one project is recorded on its state row (`failed`, counted) and the pass
carries on; a wall-clock budget stops before the next project (`budget`).
No model is called, and nothing outside the three relation tables is written:
a document mentioning a native record never creates, updates or closes one.
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Final, Protocol

from my_pa.domain.project_documents.classification import KnownParty
from my_pa.domain.project_documents.relations import (
    RULES_VERSION,
    Completeness,
    Derivation,
    DocumentVersion,
    EndpointKind,
    InputProbe,
    NativeSource,
    RelationState,
    derive,
    relation_readiness,
)

__all__ = [
    "PassReport",
    "ProjectDocumentRelationPass",
    "RelationPassLockedError",
    "RelationSettings",
    "RelationStore",
]

#: Closed per-project outcomes.
DERIVED: Final = "derived"
PARTIAL: Final = "partial"
UNCHANGED: Final = "unchanged"
FAILED: Final = "failed"
BUDGET: Final = "budget"


class RelationPassLockedError(RuntimeError):
    """Another pass holds the relation pass lock."""


@dataclass(frozen=True, slots=True)
class RelationSettings:
    """The step's switch and budgets (`MY_PA_PDI_RELATIONS_*`)."""

    enabled: bool = False
    seconds: int = 3600
    max_documents: int = 20_000
    max_chars_per_document: int = 200_000
    max_total_chars: int = 50_000_000
    max_native_per_kind: int = 5000
    max_seconds: int = 300
    max_native_chars: int = 20_000

    def budget_key(self) -> str:
        """The budgets that shape a derivation (part of the change probe)."""
        return (
            f"{self.max_documents}/{self.max_chars_per_document}/{self.max_total_chars}/"
            f"{self.max_native_per_kind}/{self.max_native_chars}"
        )


class RelationStore(Protocol):
    """What the pass needs of its store, on one transaction."""

    def registered_projects(self, principal_id: str) -> list[str]: ...

    def probe(
        self,
        principal_id: str,
        project_id: str,
        *,
        max_documents: int,
        max_native_per_kind: int,
        budget: str,
    ) -> InputProbe: ...

    def passages(
        self,
        principal_id: str,
        project_id: str,
        documents: Sequence[DocumentVersion],
        *,
        content_keys: frozenset[tuple[str, str, str]],
        max_chars_per_document: int,
        max_total_chars: int,
    ) -> list[DocumentVersion]: ...

    def native_sources(
        self, principal_id: str, project_id: str, *, per_kind: int, max_chars: int
    ) -> tuple[list[NativeSource], frozenset[EndpointKind]]: ...

    def known_parties(self, principal_id: str, project_id: str) -> list[KnownParty]: ...

    def relation_state(self, principal_id: str, project_id: str) -> RelationState | None: ...

    def known_relation_projects(self, principal_id: str) -> list[str]: ...

    def apply(
        self,
        principal_id: str,
        project_id: str,
        derivation: Derivation,
        now: datetime,
        *,
        completeness: Completeness,
    ) -> Counter[str]: ...

    def record_pass(
        self,
        principal_id: str,
        project_id: str,
        *,
        now: datetime,
        outcome: str,
        success: bool,
        input_digest: str | None,
        counts: Mapping[str, int],
        truncated: bool,
        duration_ms: int,
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class PassReport:
    """One pass: its outcome, the projects it covered, closed counts per outcome."""

    outcome: str
    projects: int
    counts: Mapping[str, int]
    outcomes: Mapping[str, str]
    dry_run: bool
    rules_version: str = RULES_VERSION
    project_counts: Mapping[str, Mapping[str, int]] = field(default_factory=dict)


class ProjectDocumentRelationPass:
    """The bounded, idempotent derivation pass (module docstring)."""

    def __init__(
        self,
        *,
        session: Callable[[], AbstractContextManager[RelationStore]],
        settings: RelationSettings,
        clock: Callable[[], datetime],
        lock: Callable[[], AbstractContextManager[bool]] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._session = session
        self._settings = settings
        self._clock = clock
        self._lock = lock
        self._monotonic = monotonic

    @property
    def settings(self) -> RelationSettings:
        return self._settings

    def status(self, principal_id: str, project_id: str | None = None) -> list[dict[str, object]]:
        """Per project (registered, or with a state row): readiness and the last pass."""
        with self._session() as store:
            projects = sorted(
                set(store.registered_projects(principal_id))
                | set(store.known_relation_projects(principal_id))
            )
            if project_id is not None:
                projects = [p for p in projects if p == project_id]
            found: list[dict[str, object]] = []
            for project in projects:
                state = store.relation_state(principal_id, project)
                found.append(
                    {
                        "project_id": project,
                        "readiness": relation_readiness(state),
                        "passes": None if state is None else state.passes,
                        "failures": None if state is None else state.failures,
                        "last_pass_utc": None if state is None else state.last_pass_at,
                        "last_outcome": None if state is None else state.last_outcome,
                        "last_success_utc": None if state is None else state.last_success_at,
                        "rules_version": None if state is None else state.rules_version,
                        "documents": None if state is None else state.documents,
                        "native_records": None if state is None else state.native_records,
                        "relations": None if state is None else state.relations,
                        "memberships": None if state is None else state.memberships,
                        "truncated": None if state is None else state.truncated,
                    }
                )
            return found

    def run_exclusive(
        self, principal_id: str, *, project_id: str | None = None, force: bool = False
    ) -> PassReport:
        """`run` under the step's lock; `RelationPassLockedError` while it is held."""
        if self._lock is None:
            return self.run(principal_id, project_id=project_id, force=force)
        with self._lock() as acquired:
            if not acquired:
                raise RelationPassLockedError
            return self.run(principal_id, project_id=project_id, force=force)

    def run(
        self,
        principal_id: str,
        *,
        project_id: str | None = None,
        force: bool = False,
        dry_run: bool = False,
    ) -> PassReport:
        settings = self._settings
        started = self._monotonic()
        with self._session() as store:
            projects = store.registered_projects(principal_id)
        if project_id is not None:
            projects = [p for p in projects if p == project_id]
        counts: Counter[str] = Counter()
        outcomes: dict[str, str] = {}
        per_project: dict[str, Mapping[str, int]] = {}
        for project in projects:
            if self._monotonic() - started > settings.max_seconds:
                outcomes[project] = BUDGET
                counts[BUDGET] += 1
                continue
            project_started = self._monotonic()
            try:
                outcome, found = self._project(
                    store_factory=self._session,
                    principal_id=principal_id,
                    project_id=project,
                    force=force,
                    dry_run=dry_run,
                    started=project_started,
                )
            except Exception:
                outcome, found = FAILED, Counter({"failed": 1})
                if not dry_run:
                    with self._session() as store:
                        store.record_pass(
                            principal_id,
                            project,
                            now=self._clock(),
                            outcome=FAILED,
                            success=False,
                            input_digest=None,
                            counts={},
                            truncated=False,
                            duration_ms=self._elapsed_ms(project_started),
                        )
            outcomes[project] = outcome
            counts[outcome] += 1
            counts.update({k: v for k, v in found.items() if k not in (outcome,)})
            per_project[project] = dict(sorted(found.items()))
        if not projects:
            overall = "no_projects"
        elif FAILED in outcomes.values():
            overall = "failed" if all(v == FAILED for v in outcomes.values()) else "partial"
        elif BUDGET in outcomes.values() or PARTIAL in outcomes.values():
            overall = "partial"
        else:
            overall = "done"
        return PassReport(
            outcome=overall,
            projects=len(projects),
            counts=dict(sorted(counts.items())),
            outcomes=dict(sorted(outcomes.items())),
            dry_run=dry_run,
            project_counts=per_project,
        )

    def _elapsed_ms(self, started: float) -> int:
        return max(0, int((self._monotonic() - started) * 1000))

    def _project(
        self,
        *,
        store_factory: Callable[[], AbstractContextManager[RelationStore]],
        principal_id: str,
        project_id: str,
        force: bool,
        dry_run: bool,
        started: float,
    ) -> tuple[str, Counter[str]]:
        settings = self._settings
        with store_factory() as store:
            probe = store.probe(
                principal_id,
                project_id,
                max_documents=settings.max_documents,
                max_native_per_kind=settings.max_native_per_kind,
                budget=settings.budget_key(),
            )
            state = store.relation_state(principal_id, project_id)
            if (
                not force
                and state is not None
                and state.last_success_at is not None
                and state.rules_version == RULES_VERSION
                and state.input_digest == probe.digest
            ):
                # Nothing the rules read changed: no text is read and nothing is written
                # but the state row.
                found: Counter[str] = Counter({"documents": len(probe.documents)})
                if not dry_run:
                    store.record_pass(
                        principal_id,
                        project_id,
                        now=self._clock(),
                        outcome=UNCHANGED,
                        success=True,
                        input_digest=probe.digest,
                        counts={
                            "documents": len(probe.documents),
                            "native_records": sum(probe.native_counts.values()),
                            "relations": state.relations or 0,
                            "memberships": state.memberships or 0,
                        },
                        truncated=state.truncated,
                        duration_ms=self._elapsed_ms(started),
                    )
                return UNCHANGED, found
            documents = store.passages(
                principal_id,
                project_id,
                probe.documents,
                content_keys=probe.content_keys,
                max_chars_per_document=settings.max_chars_per_document,
                max_total_chars=settings.max_total_chars,
            )
            natives, natives_cut = store.native_sources(
                principal_id,
                project_id,
                per_kind=settings.max_native_per_kind,
                max_chars=settings.max_native_chars,
            )
            parties = store.known_parties(principal_id, project_id)
            completeness = Completeness(
                read_documents=frozenset(d.key for d in documents),
                cut_documents=frozenset(d.key for d in documents if d.content_truncated),
                cut_native_kinds=probe.cut_native_kinds | natives_cut,
                documents_complete=not probe.documents_cut,
            )
            derivation = derive(project_id, documents, natives, parties)
            found = Counter(derivation.counts)
            if probe.documents_cut:
                found["documents_cut"] = 1
            if completeness.cut_documents:
                found["documents_content_cut"] = len(completeness.cut_documents)
            for kind in sorted(completeness.cut_native_kinds):
                found[f"native_cut_{kind.value}"] = 1
            truncated = (
                probe.documents_cut
                or bool(completeness.cut_documents)
                or bool(completeness.cut_native_kinds)
            )
            if dry_run:
                return (PARTIAL if truncated else DERIVED), found
            now = self._clock()
            found.update(
                store.apply(principal_id, project_id, derivation, now, completeness=completeness)
            )
            outcome = PARTIAL if truncated else DERIVED
            store.record_pass(
                principal_id,
                project_id,
                now=now,
                outcome=outcome,
                success=True,
                input_digest=probe.digest,
                counts=derivation.counts,
                truncated=truncated,
                duration_ms=self._elapsed_ms(started),
            )
            return outcome, found

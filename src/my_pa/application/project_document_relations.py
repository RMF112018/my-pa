"""WP-PDI-5: the document family and relation derivation pass (PDI-PLAT-10, PLAT-11).

One pass covers every registered project of the Principal with an active INDEX
head (or the one project named), each in its own transaction. WP-PDI-24 makes
it complete: nothing is cut; the budgets pace how many passes a project's
*sweep* takes, never what it derives.

1. probe the inputs cheaply (`probe`: every current version with its metadata
   and digest, the current content object versions, every native record id and
   version, the known parties, the rules' read windows and the rules version;
   ids and versions only, never text). A project whose last sweep is *complete*
   (not `truncated`) and whose probe digest and rules version equal it is
   `unchanged`: nothing but its state row is written and no text is read
   (idempotent; `rebuild` forces). A sweep still in progress never answers
   `unchanged`: the pass resumes it (the WP-PDI-24 fix: before, a partial pass
   recorded its digest and the next pass skipped everything it had missed);
2. derive the *layout* in full (`relations.layout`): every membership and every
   family, revision, duplicate and response relation, from every version's
   name, path, digest and head passages (the first `HEAD_PASSAGES`, streamed one
   version at a time) and the schedule activities' codes;
3. scan the sweep's next *window*: whole versions in key order from the stored
   cursor, then whole native records in kind and id order, each read streamed
   (`relations.ContentScan`: one rules window of passages held at a time; a
   native record's whole text), until the pass's pacing is spent: its
   wall-clock budget (`max_seconds`, from the pass's start), characters read
   (`max_total_chars`), versions (`max_documents`) or native records of one
   kind (`max_native_per_kind`). A window always takes at least one unit, so
   every pass makes progress, and never stops inside one;
4. apply (`Coverage`): new rows inserted, changed rows refreshed, and the live
   rows the pass answers for (the layout's, and the window's sources') that are
   no longer derived made `stale`, as are rows whose endpoint is no longer
   current. A row whose source lies outside the window keeps its state until
   the window that reads it. Nothing is ever deleted;
5. record the pass: `derived` when the sweep reached its end (the state's
   digest is the sweep's starting digest, so inputs that changed during the
   sweep start a new one next pass), else `resuming` with the cursor (versions
   and native records settled) in the state's `documents` and `native_records`
   and `truncated` set.

`dry_run` derives the next window and reports counts without writing. A
failure in one project is recorded on its state row (`failed`, counted; the
cursor is kept) and the pass carries on; a wall-clock budget spent before a
project starts stops there (`budget`). No model is called, and nothing outside
the three relation tables is written: a document mentioning a native record
never creates, updates or closes one.
"""

from __future__ import annotations

import hashlib
import math
import re
import time
from collections import Counter
from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, closing
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Final, Protocol

from my_pa.domain.project_documents.classification import KnownParty, Passage
from my_pa.domain.project_documents.relations import (
    RULES_VERSION,
    ContentScan,
    Coverage,
    Derivation,
    DocumentHead,
    DocumentVersion,
    Endpoint,
    EndpointKind,
    InputProbe,
    Layout,
    NativeSource,
    Relation,
    RelationContext,
    RelationState,
    assemble,
    head_of,
    layout,
    native_relations,
    relation_id_for,
    relation_readiness,
)

__all__ = [
    "PassReport",
    "ProjectDocumentRelationPass",
    "RelationPassLockedError",
    "RelationSettings",
    "RelationStore",
    "StoredOutcome",
    "unit_hash",
]

#: Closed per-project outcomes.
DERIVED: Final = "derived"
RESUMING: Final = "resuming"
UNCHANGED: Final = "unchanged"
FAILED: Final = "failed"
BUDGET: Final = "budget"
#: Failures in a row raised while one unit's text was read, after which a pass
#: reads that unit alone at the cursor; one more failure there and it is skipped.
MAX_UNIT_FAILURES: Final = 3
#: Native records read at once while a window is scanned.
_NATIVE_FETCH: Final = 50


class RelationPassLockedError(RuntimeError):
    """Another pass holds the relation pass lock."""


@dataclass(frozen=True, slots=True)
class RelationSettings:
    """The step's switch, its pacing and the rules' read windows (`MY_PA_PDI_RELATIONS_*`).

    `max_documents`, `max_total_chars`, `max_native_per_kind` and `max_seconds`
    pace one pass of one project's sweep (the rest resumes next pass); none of
    them ever drops an input. `max_chars_per_document` and `max_native_chars` are
    the windows the rules read at once (a longer version or record is read in
    more windows, never cut); they shape the derivation, so they are digested.
    """

    enabled: bool = False
    seconds: int = 3600
    max_documents: int = 20_000
    max_chars_per_document: int = 200_000
    max_total_chars: int = 50_000_000
    max_native_per_kind: int = 5000
    max_seconds: int = 300
    max_native_chars: int = 20_000

    def window_key(self) -> str:
        """The read windows that shape a derivation (part of the change probe)."""
        return f"{self.max_chars_per_document}/{self.max_native_chars}"


class RelationStore(Protocol):
    """What the pass needs of its store, on one transaction."""

    def registered_projects(self, principal_id: str) -> list[str]: ...

    def probe(self, principal_id: str, project_id: str, *, window: str) -> InputProbe: ...

    def head_passages(
        self,
        principal_id: str,
        project_id: str,
        documents: Sequence[DocumentVersion],
        *,
        content_keys: frozenset[tuple[str, str, str]],
    ) -> Generator[tuple[tuple[str, str], tuple[Passage, ...]]]: ...

    def document_passages(
        self,
        principal_id: str,
        project_id: str,
        documents: Sequence[DocumentVersion],
        *,
        content_keys: frozenset[tuple[str, str, str]],
    ) -> Generator[tuple[tuple[str, str], Passage]]: ...

    def activity_sources(self, principal_id: str, project_id: str) -> list[NativeSource]: ...

    def native_texts(
        self, principal_id: str, project_id: str, natives: Sequence[Endpoint]
    ) -> list[NativeSource]: ...

    def known_parties(self, principal_id: str, project_id: str) -> list[KnownParty]: ...

    def current_totals(self, principal_id: str, project_id: str) -> tuple[int, int]: ...

    def relation_state(self, principal_id: str, project_id: str) -> RelationState | None: ...

    def known_relation_projects(self, principal_id: str) -> list[str]: ...

    def apply(
        self,
        principal_id: str,
        project_id: str,
        derivation: Derivation,
        now: datetime,
        *,
        coverage: Coverage,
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
    #: Per project, the units (`drive/item`, or a native record id) this pass found
    #: unreadable and moved past (WP-PDI-24: named, never silent).
    unreadable: Mapping[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(slots=True)
class _Window:
    """What one pass's window scanned."""

    relations: list[Relation] = field(default_factory=list)
    counts: Counter[str] = field(default_factory=Counter)
    documents: set[tuple[str, str]] = field(default_factory=set)
    natives: set[tuple[EndpointKind, str]] = field(default_factory=set)
    next_document: int = 0
    next_native: int = 0
    chars: int = 0
    units: int = 0
    unreadable: list[str] = field(default_factory=list)
    #: Whether this window skipped the unit at its cursor after failures.
    skipped: bool = False


class _HeadsStoreWideError(RuntimeError):
    """More heads failed than bad rows explain: a store-wide fault (fails the pass)."""

    def __init__(self, held: tuple[str, ...]) -> None:
        super().__init__("heads_unreadable")
        self.held = held


class _UnitReadError(Exception):
    """A store or stream error raised while one unit's own text was being read."""

    def __init__(self, unit: str) -> None:
        super().__init__("unit_read_failed")
        self.unit = unit


def unit_hash(unit: str) -> str:
    """The opaque tag a stored outcome names a unit by (its id never leaves the pass)."""
    return hashlib.sha256(f"pdi-relations-unit\x1e{unit}".encode()).hexdigest()[:10]


_OUTCOME: Final = re.compile(
    r"^(?P<base>[a-z]+)(?:_u(?P<n>[0-9]{1,2})_(?P<unit>[0-9a-f]{10}))?"
    r"(?:_s(?P<s>[0-9a-f]{10}))?(?:_h(?P<h>[0-9a-f]{10}))?"
    r"(?:_r(?P<r>[0-9]{1,4}))?(?:_e(?P<e>[0-9]{1,4}))?$"
)


@dataclass(frozen=True, slots=True)
class StoredOutcome:
    """The stored outcome code, a closed code that also carries a sweep's failure facts.

    `base[_u<n>_<tag>][_s<tag>][_h<tag>][_r<k>][_e<m>]`: `n` failures in a row
    while the tagged unit was read (cleared once it is read or skipped), the unit
    a sweep last skipped after failures and the version whose head a sweep last
    held (each cleared once read; skipped or held again by the next sweep, the
    gap is final), `k` units this sweep found unreadable or skipped, `m`
    versions whose head the last pass could not read. Tags are 10 hex
    characters; at most 60 characters in all, within the state's code check.
    """

    base: str
    unit_failures: int = 0
    unit: str | None = None
    unreadable: int = 0
    heads_unreadable: int = 0
    skipped: str | None = None
    held: str | None = None

    @classmethod
    def parse(cls, outcome: str | None) -> StoredOutcome:
        found = _OUTCOME.match(outcome or "")
        if found is None:
            return cls(outcome or "")
        return cls(
            found["base"],
            int(found["n"] or 0),
            found["unit"],
            int(found["r"] or 0),
            int(found["e"] or 0),
            found["s"],
            found["h"],
        )

    def code(self) -> str:
        text = self.base
        if self.unit is not None and self.unit_failures:
            text += f"_u{min(self.unit_failures, 99)}_{self.unit}"
        if self.skipped is not None:
            text += f"_s{self.skipped}"
        if self.held is not None:
            text += f"_h{self.held}"
        if self.unreadable:
            text += f"_r{min(self.unreadable, 9999)}"
        if self.heads_unreadable:
            text += f"_e{min(self.heads_unreadable, 9999)}"
        return text


@dataclass(frozen=True, slots=True)
class _Start:
    """Where a pass's window starts and how it reads."""

    documents: int
    natives: int
    sweep: str
    #: Whether this pass resumes the stored sweep (not a new one).
    resuming: bool = False
    #: Units the sweep found unreadable or skipped before this pass.
    unreadable: int = 0
    #: Read each unit through its own stream (one version, one native record), so
    #: a store failure is blamed on the unit that caused it: a tagged unit failed
    #: and lies ahead (a batch failure is first blamed on the unit being read).
    isolating: bool = False
    #: Skip the unit at the cursor as unreadable (read alone, it failed again).
    skip: bool = False
    #: Stop the window before this unit position (documents, then natives): the
    #: tagged unit lies ahead, so the next pass resumes exactly at it.
    stop_at: int | None = None


def _failed(before: StoredOutcome, unit: str | None) -> StoredOutcome:
    """The failed pass's code: only an error raised while one unit was read counts
    toward that unit; any other failure keeps the count as it was."""
    if unit is None:
        return replace(before, base=FAILED, heads_unreadable=0)
    tag = unit_hash(unit)
    count = before.unit_failures + 1 if before.unit == tag else 1
    return replace(before, base=FAILED, unit_failures=count, unit=tag, heads_unreadable=0)


def _resumable(outcome: str | None) -> bool:
    return StoredOutcome.parse(outcome).base in (RESUMING, FAILED)


def _settled(state: RelationState | None) -> bool:
    """Whether the last recorded sweep is complete under the current rules."""
    return (
        state is not None
        and state.last_success_at is not None
        and state.rules_version == RULES_VERSION
        and not state.truncated
    )


class ProjectDocumentRelationPass:
    """The bounded, resumable, idempotent derivation pass (module docstring)."""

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
        self._unreadable: dict[str, tuple[str, ...]] = {}

    @property
    def settings(self) -> RelationSettings:
        return self._settings

    def status(self, principal_id: str, project_id: str | None = None) -> list[dict[str, object]]:
        """Per project (registered, or with a state row): readiness, the last pass and
        the sweep's progress (what is settled, what remains)."""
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
                documents, natives = store.current_totals(principal_id, project)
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
                        **_progress(state, documents, natives),
                        **self._stuck(store, principal_id, project, state),
                    }
                )
            return found

    def _stuck(
        self, store: RelationStore, principal_id: str, project_id: str, state: RelationState | None
    ) -> dict[str, object]:
        """The sweep's failure facts from the stored outcome: failures in a row at one
        unit (and that unit, while it holds the sweep), and units found unreadable."""
        code = StoredOutcome.parse(None if state is None else state.last_outcome)
        found: dict[str, object] = {
            "unit_failures": code.unit_failures,
            "stuck_at": None,
            "units_unreadable": code.unreadable + code.heads_unreadable,
            # A failed pass that carries held heads failed for a store-wide head fault.
            "heads_store_wide": code.base == FAILED and code.heads_unreadable > 0,
        }
        if code.unit is None or not code.unit_failures:
            return found
        # Only while a unit is failing: the tag names it, the probe gives its id.
        probe = store.probe(principal_id, project_id, window=self._settings.window_key())
        for unit in _unit_ids(probe):
            if unit_hash(unit) == code.unit:
                found["stuck_at"] = unit
                break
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
        unreadable: dict[str, tuple[str, ...]] = {}
        self._unreadable = unreadable
        for project in projects:
            if self._monotonic() - started > settings.max_seconds:
                outcomes[project] = BUDGET
                counts[BUDGET] += 1
                continue
            project_started = self._monotonic()
            try:
                outcome, found = self._project(
                    principal_id=principal_id,
                    project_id=project,
                    force=force,
                    dry_run=dry_run,
                    started=project_started,
                    deadline=started + settings.max_seconds,
                )
            except Exception as error:
                outcome, found = FAILED, Counter({"failed": 1})
                store_wide = error if isinstance(error, _HeadsStoreWideError) else None
                if store_wide is not None:
                    # Its own cause: counted, and the first held versions named by id.
                    found["heads_store_wide"] = 1
                    found["heads_held"] = len(store_wide.held)
                    unreadable[project] = store_wide.held[:MAX_HELD_HEADS]
                if not dry_run:
                    with self._session() as store:
                        before = store.relation_state(principal_id, project)
                        code = _failed(
                            StoredOutcome.parse(None if before is None else before.last_outcome),
                            error.unit if isinstance(error, _UnitReadError) else None,
                        )
                        if store_wide is not None:
                            # `failed_..._e<n>`: a failed pass that held heads.
                            code = replace(code, heads_unreadable=len(store_wide.held))
                        found["unit_failures"] = code.unit_failures
                        store.record_pass(
                            principal_id,
                            project,
                            now=self._clock(),
                            outcome=code.code(),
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
        elif BUDGET in outcomes.values() or RESUMING in outcomes.values():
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
            unreadable=dict(sorted(unreadable.items())),
        )

    def _elapsed_ms(self, started: float) -> int:
        return max(0, int((self._monotonic() - started) * 1000))

    def _project(
        self,
        *,
        principal_id: str,
        project_id: str,
        force: bool,
        dry_run: bool,
        started: float,
        deadline: float,
    ) -> tuple[str, Counter[str]]:
        settings = self._settings
        with self._session() as store:
            probe = store.probe(principal_id, project_id, window=settings.window_key())
            state = store.relation_state(principal_id, project_id)
            if (
                not force
                and state is not None
                and _settled(state)
                and state.input_digest == probe.digest
            ):
                # A complete sweep of these exact inputs: no text is read and nothing
                # is written but the state row.
                found: Counter[str] = Counter({"documents": len(probe.documents)})
                if not dry_run:
                    store.record_pass(
                        principal_id,
                        project_id,
                        now=self._clock(),
                        outcome=replace(
                            StoredOutcome.parse(state.last_outcome),
                            base=UNCHANGED,
                            unit_failures=0,
                            unit=None,
                        ).code(),
                        success=True,
                        input_digest=probe.digest,
                        counts={
                            "documents": len(probe.documents),
                            "native_records": len(probe.natives),
                            "relations": state.relations or 0,
                            "memberships": state.memberships or 0,
                        },
                        truncated=False,
                        duration_ms=self._elapsed_ms(started),
                    )
                return UNCHANGED, found
            prior = StoredOutcome.parse(None if state is None else state.last_outcome)
            start = _resume(state, probe, force=force)
            first_document, first_native, sweep = start.documents, start.natives, start.sweep
            if start.skip and prior.skipped != prior.unit:
                # A unit skipped after failures is retried by the next sweep; skipped
                # again there (the same tag), the gap is final until inputs change.
                sweep = _dirty(sweep)
        # Heads are read in their own transactions, so a store failure on one
        # version's head is found (by halving) and named, never failing the pass.
        heads: dict[tuple[str, str], DocumentHead] = {}
        heads_unreadable: list[str] = []
        held: list[DocumentVersion] = []
        self._heads(
            principal_id,
            project_id,
            probe,
            list(probe.documents),
            heads,
            heads_unreadable,
            held,
            deadline,
            len(probe.documents),
        )
        # One tag for the whole held set: a version newly held changes it, so every
        # held version gets its retry sweep before the gap is final.
        held_tag = (
            unit_hash("\x1f".join(sorted(unit_hash(_head_unit(d)) for d in held))) if held else None
        )
        if held_tag is not None and held_tag != prior.held:
            # A head lost to a store fault is read again by the next sweep; lost
            # again there (the same version), the gap is final until inputs change.
            sweep = _dirty(sweep)
        heads_unreadable.extend(f"{d.drive_id}/{d.item_id}" for d in held)
        with self._session() as store:
            found_layout = _isolated_layout(
                project_id,
                probe.documents,
                heads,
                natives=probe.natives,
                activities=store.activity_sources(principal_id, project_id),
                parties=store.known_parties(principal_id, project_id),
                unreadable=heads_unreadable,
            )
            window = self._window(
                store,
                principal_id,
                project_id,
                probe,
                found_layout.context,
                start=start,
                deadline=deadline,
            )
            if window.unreadable or heads_unreadable:
                self._unreadable[project_id] = tuple(
                    dict.fromkeys([*heads_unreadable, *window.unreadable])
                )
            window.counts["units_unreadable"] += len(heads_unreadable)
            derivation = assemble(
                project_id,
                [*found_layout.relations, *window.relations],
                found_layout.members,
                Counter(found_layout.counts) + window.counts,
                documents=len(probe.documents),
                native_records=len(probe.natives),
            )
            complete = window.next_document >= len(probe.documents) and window.next_native >= len(
                probe.natives
            )
            found = Counter(derivation.counts)
            found.update(
                _window_counts(
                    probe,
                    window,
                    first_document=first_document,
                    first_native=first_native,
                    restarted=state is not None
                    and state.truncated
                    and first_document == 0
                    and first_native == 0,
                )
            )
            outcome = DERIVED if complete else RESUMING
            code = _success(
                outcome,
                prior,
                start,
                probe,
                window,
                heads_unreadable=len(heads_unreadable),
            )
            # Every head read this pass, the memory is cleared.
            code = replace(code, held=held_tag)
            if dry_run:
                return outcome, found
            now = self._clock()
            coverage = Coverage(
                documents=frozenset(document.key for document in probe.documents),
                natives=frozenset(
                    (native.kind, native.record_id or "") for native in probe.natives
                ),
                scanned_documents=frozenset(window.documents),
                scanned_natives=frozenset(window.natives),
                held=frozenset(document.key for document in held),
            )
            applied = store.apply(principal_id, project_id, derivation, now, coverage=coverage)
            found.update(applied)
            store.record_pass(
                principal_id,
                project_id,
                now=now,
                outcome=code.code(),
                success=True,
                input_digest=sweep,
                counts={
                    "documents": window.next_document,
                    "native_records": window.next_native,
                    "relations": applied["relations_live"],
                    "memberships": applied["memberships_live"],
                },
                truncated=not complete,
                duration_ms=self._elapsed_ms(started),
            )
            return outcome, found

    def _heads(
        self,
        principal_id: str,
        project_id: str,
        probe: InputProbe,
        documents: list[DocumentVersion],
        heads: dict[tuple[str, str], DocumentHead],
        unreadable: list[str],
        held: list[DocumentVersion],
        deadline: float,
        total: int,
    ) -> int:
        """Read `documents`' heads in one transaction; should the store fail, read
        each half in its own, down to the single versions it fails on (`held`:
        their heads are left out of this pass and their rows keep their state). A
        rule error in one head is named in `unreadable`. Returns how many versions
        were held.

        The fault is store-wide, and fails the pass (untagged), once more versions
        are held than `_store_wide` allows of the project's `total` (checked as
        each is held, so a store-wide fault costs a bounded number of reads), or
        when the pass runs out of time while halving: never a pass without heads.
        A project of one or two versions cannot tell the two apart; its failing
        heads are held (their rows keep their state, and the next sweep retries).
        """
        if not documents:
            return 0
        found: dict[tuple[str, str], DocumentHead] = {}
        broken: list[str] = []
        by_key = {document.key: document for document in documents}
        try:
            with (
                self._session() as store,
                closing(
                    store.head_passages(
                        principal_id, project_id, documents, content_keys=probe.content_keys
                    )
                ) as stream,
            ):
                for key, passages in stream:
                    if key in by_key:
                        try:
                            found[key] = head_of(by_key[key], passages)
                        except Exception:
                            broken.append(f"{key[0]}/{key[1]}")
        except Exception:
            if self._monotonic() >= deadline:
                raise
            if len(documents) == 1:
                held.append(documents[0])
                if _store_wide(len(held), total):
                    raise _HeadsStoreWideError(
                        tuple(f"{d.drive_id}/{d.item_id}" for d in held)
                    ) from None
                return 1
            middle = len(documents) // 2
            return sum(
                self._heads(
                    principal_id, project_id, probe, half, heads, unreadable, held, deadline, total
                )
                for half in (documents[:middle], documents[middle:])
            )
        heads.update(found)
        unreadable.extend(broken)
        return 0

    def _spent(self, window: _Window, deadline: float, *, documents: int, natives: int) -> bool:
        """Whether the pass's pacing is spent (never before one unit is scanned)."""
        settings = self._settings
        if window.units == 0:
            return False
        return (
            self._monotonic() >= deadline
            or window.chars >= settings.max_total_chars
            or documents >= settings.max_documents
            or natives >= settings.max_native_per_kind
        )

    def _window(
        self,
        store: RelationStore,
        principal_id: str,
        project_id: str,
        probe: InputProbe,
        context: RelationContext,
        *,
        start: _Start,
        deadline: float,
    ) -> _Window:
        """Scan whole versions, then whole native records, from the cursor until the
        pass's pacing is spent (or the window reaches `start.stop_at`).

        A unit the rules cannot read (any error while its own text is scanned) is
        named unreadable, counted and moved past; its stored rows keep their state.
        A store or stream error while a unit's text is read fails the pass tagged
        with that unit (`_UnitReadError`); any other error fails it untagged.
        """
        settings = self._settings
        window = _Window(next_document=start.documents, next_native=start.natives)
        isolating = start.isolating
        documents = probe.documents
        natives = probe.natives
        if start.skip and window.next_document < len(documents):
            # Read alone, it failed again: named unreadable, moved past this sweep.
            skipped = documents[window.next_document]
            window.unreadable.append(f"{skipped.drive_id}/{skipped.item_id}")
            window.skipped = True
            window.next_document += 1
            window.units += 1
            window.counts["units_unreadable"] += 1
            window.counts["units_skipped"] += 1
        elif start.skip and window.next_native < len(natives):
            window.unreadable.append(natives[window.next_native].record_id or "")
            window.skipped = True
            window.next_native += 1
            window.units += 1
            window.counts["units_unreadable"] += 1
            window.counts["units_skipped"] += 1
        scanned_documents = 0
        stopped = False
        # An approach streams nothing at or past the unit it stops before; an
        # isolating pass streams each version on its own.
        end = start.stop_at if start.stop_at is not None else len(documents)
        remaining = list(documents[window.next_document : end])
        chunks = [[d] for d in remaining] if isolating else ([remaining] if remaining else [])
        for chunk in chunks:
            if stopped:
                break
            position = {document.key: index for index, document in enumerate(chunk)}
            with closing(
                store.document_passages(
                    principal_id, project_id, chunk, content_keys=probe.content_keys
                )
            ) as stream:
                pending = _Peek(stream)
                for read, document in enumerate(chunk):
                    if self._spent(window, deadline, documents=scanned_documents, natives=0):
                        stopped = True
                        break
                    unit = f"{document.drive_id}/{document.item_id}"
                    scan = ContentScan(
                        document, context, scan_chars=settings.max_chars_per_document
                    )
                    broken = False
                    try:
                        while (head := pending.peek()) is not None and head[0] == document.key:
                            if not broken:
                                try:
                                    scan.feed(head[1])
                                except Exception:
                                    broken = True
                            pending.next()
                        head = pending.peek()
                    except Exception as error:
                        raise _UnitReadError(unit) from error
                    if head is not None and position.get(head[0], -1) <= read:
                        # The stream left the probe's order: fail closed, never skip text.
                        raise RuntimeError("passage_order")
                    if not broken:
                        try:
                            relations, counts = scan.finish()
                            for relation in relations:
                                relation_id_for(project_id, relation)
                        except Exception:
                            broken = True
                    if broken:
                        window.unreadable.append(unit)
                        window.counts["units_unreadable"] += 1
                    else:
                        window.relations.extend(relations)
                        window.counts.update(counts)
                        window.documents.add(document.key)
                    window.chars += scan.chars
                    window.units += 1
                    scanned_documents += 1
                    window.next_document += 1
        if (
            stopped
            or window.next_document < len(documents)
            or start.stop_at == len(documents) + window.next_native
        ):
            return window
        index = window.next_native
        per_kind: Counter[EndpointKind] = Counter()
        while index < len(natives):
            limit = index + (1 if isolating else _NATIVE_FETCH)
            if start.stop_at is not None:
                limit = min(limit, start.stop_at - len(documents))
            batch = list(natives[index:limit])
            if not batch:
                return window
            try:
                texts = {
                    (n.kind, n.record_id): n
                    for n in store.native_texts(principal_id, project_id, batch)
                }
            except Exception as error:
                raise _UnitReadError(batch[0].record_id or "") from error
            for native in batch:
                if len(documents) + window.next_native == start.stop_at or self._spent(
                    window,
                    deadline,
                    documents=0,
                    natives=per_kind[native.kind],
                ):
                    return window
                key = (native.kind, native.record_id or "")
                source = texts.get(key)
                broken = False
                if source is not None:
                    try:
                        relations, counts = native_relations(
                            source, context, scan_chars=settings.max_native_chars
                        )
                        for relation in relations:
                            relation_id_for(project_id, relation)
                    except Exception:
                        broken = True
                    else:
                        window.relations.extend(relations)
                        window.counts.update(counts)
                    window.chars += len(source.text)
                if broken:
                    window.unreadable.append(native.record_id or "")
                    window.counts["units_unreadable"] += 1
                else:
                    window.natives.add(key)
                per_kind[native.kind] += 1
                window.units += 1
                window.next_native += 1
                index += 1
        return window


class _Peek:
    """A one-item lookahead over the passage stream."""

    def __init__(self, stream: Iterator[tuple[tuple[str, str], Passage]]) -> None:
        self._stream = stream
        self._head: tuple[tuple[str, str], Passage] | None = None
        self._done = False

    def peek(self) -> tuple[tuple[str, str], Passage] | None:
        if self._head is None and not self._done:
            self._head = next(self._stream, None)
            self._done = self._head is None
        return self._head

    def next(self) -> None:
        self._head = None


def _dirty(sweep: str) -> str:
    """A sweep digest no probe can equal: the inputs changed while it ran."""
    return hashlib.sha256(f"pdi-relations-dirty\x1e{sweep}".encode()).hexdigest()


def _resume(state: RelationState | None, probe: InputProbe, *, force: bool) -> _Start:
    """Where this pass's window starts, how it reads, and the digest its sweep is
    recorded under.

    An unfinished sweep under the current rules resumes at its cursor (its
    versions and native records settled, clamped to the current inputs) and is
    never restarted by an input change: a pass that sees a probe other than the
    sweep's records the sweep as *dirty* (a digest no probe equals), so once it
    ends the next pass starts a new sweep, and a unit a deletion moved past the
    cursor is read then. A rules change, `force` or a state from before
    WP-PDI-24 start a new sweep.

    A unit whose reads failed `MAX_UNIT_FAILURES` times in a row (the stored
    outcome tags it, `_UnitReadError`) is approached: the window stops just before
    it, so the next pass resumes exactly there; a resumed pass with that very unit
    at its cursor reads it alone, and if that fails too the following pass skips
    it (by its tag, never by position alone).
    """
    prior = StoredOutcome.parse(None if state is None else state.last_outcome)
    if (
        force
        or state is None
        or not state.truncated
        or state.rules_version != RULES_VERSION
        or not _resumable(state.last_outcome)
        or state.input_digest is None
    ):
        start = _Start(0, 0, probe.digest)
    else:
        sweep = state.input_digest
        if sweep != probe.digest:
            sweep = _dirty(sweep)
        start = _Start(
            min(state.documents or 0, len(probe.documents)),
            min(state.native_records or 0, len(probe.natives)),
            sweep,
            resuming=True,
            unreadable=prior.unreadable,
        )
    if force or prior.unit is None or not prior.unit_failures:
        return start
    cursor = _position(probe, start.documents, start.natives)
    at = _find(probe, prior.unit, cursor)
    if at is None:
        return start
    # A failing unit lies ahead: read one unit per stream until it is found.
    start = replace(start, isolating=True)
    if prior.unit_failures < MAX_UNIT_FAILURES:
        return start
    if start.resuming and at == cursor:
        return replace(start, skip=prior.unit_failures > MAX_UNIT_FAILURES)
    return replace(start, stop_at=at)


#: At most this many versions' heads are held in one pass, whatever the size.
MAX_HELD_HEADS: Final = 8


def _store_wide(held: int, total: int) -> bool:
    """Whether `held` failing heads of `total` are a store-wide fault, not bad rows:
    more than `MAX_HELD_HEADS`, or three or more that are over half the project."""
    return held > MAX_HELD_HEADS or (held >= 3 and 2 * held > total)


def _head_unit(document: DocumentVersion) -> str:
    """The unit a version's head is tagged as (distinct from its content's tag)."""
    return f"head\x1e{document.drive_id}/{document.item_id}"


def _position(probe: InputProbe, documents: int, natives: int) -> int:
    """A cursor as one unit position: versions first, then native records."""
    return documents if documents < len(probe.documents) else len(probe.documents) + natives


def _unit_ids(probe: InputProbe) -> list[str]:
    return [f"{d.drive_id}/{d.item_id}" for d in probe.documents] + [
        n.record_id or "" for n in probe.natives
    ]


def _find(probe: InputProbe, tag: str, cursor: int) -> int | None:
    """The position at or after `cursor` of the unit `tag` names, if it is there."""
    for index, unit in enumerate(_unit_ids(probe)[cursor:], start=cursor):
        if unit_hash(unit) == tag:
            return index
    return None


def _success(
    outcome: str,
    prior: StoredOutcome,
    start: _Start,
    probe: InputProbe,
    window: _Window,
    *,
    heads_unreadable: int,
) -> StoredOutcome:
    """A successful pass's code: the sweep's unreadable units so far, the heads it
    could not read, the failing unit's count while that unit is still ahead, and
    the unit last skipped after failures until it is read."""
    end = _position(probe, window.next_document, window.next_native)
    keep = prior.unit is not None and (_find(probe, prior.unit, end) is not None)
    skipped = prior.skipped
    if window.skipped:
        skipped = prior.unit
    elif skipped is not None:
        read = {unit_hash(f"{drive}/{item}") for drive, item in window.documents}
        read |= {unit_hash(record) for _, record in window.natives}
        if skipped in read:
            skipped = None
    return StoredOutcome(
        outcome,
        prior.unit_failures if keep else 0,
        prior.unit if keep else None,
        start.unreadable + len(window.unreadable),
        heads_unreadable,
        skipped,
    )


def _isolated_layout(
    project_id: str,
    documents: Sequence[DocumentVersion],
    heads: Mapping[tuple[str, str], DocumentHead],
    *,
    natives: Sequence[Endpoint],
    activities: Sequence[NativeSource],
    parties: Sequence[KnownParty],
    unreadable: list[str],
) -> Layout:
    """`layout`, with any version whose own data breaks it left out and named.

    Should the whole layout fail, each version is laid out alone; those that fail
    alone are named unreadable and the layout runs again without them. A failure
    that no single version explains fails the pass (untagged).
    """
    try:
        return layout(
            project_id, documents, heads, natives=natives, activities=activities, parties=parties
        )
    except Exception:
        broken: set[tuple[str, str]] = set()
        for document in documents:
            alone = {document.key: heads[document.key]} if document.key in heads else {}
            try:
                layout(project_id, [document], alone, natives=(), activities=(), parties=())
            except Exception:
                broken.add(document.key)
                unreadable.append(f"{document.drive_id}/{document.item_id}")
        if not broken:
            raise
        return layout(
            project_id,
            [d for d in documents if d.key not in broken],
            {k: v for k, v in heads.items() if k not in broken},
            natives=natives,
            activities=activities,
            parties=parties,
        )


def _window_counts(
    probe: InputProbe,
    window: _Window,
    *,
    first_document: int,
    first_native: int,
    restarted: bool,
) -> Counter[str]:
    """The pass's progress: what it scanned, what remains and how many passes that is."""
    remaining = (len(probe.documents) - window.next_document) + (
        len(probe.natives) - window.next_native
    )
    counts: Counter[str] = Counter(
        {
            "documents_scanned": window.next_document - first_document,
            "native_records_scanned": window.next_native - first_native,
            "documents_settled": window.next_document,
            "native_records_settled": window.next_native,
            "documents_remaining": len(probe.documents) - window.next_document,
            "native_records_remaining": len(probe.natives) - window.next_native,
            "chars_read": window.chars,
            "passes_remaining": math.ceil(remaining / window.units) if window.units else 0,
        }
    )
    if first_document or first_native:
        counts["sweep_resumed"] = 1
    if restarted:
        counts["sweep_restarted"] = 1
    return counts


def _progress(state: RelationState | None, documents: int, natives: int) -> dict[str, object]:
    """The status read's progress block: the sweep, what is settled, what remains."""
    if state is None or state.last_success_at is None:
        return {
            "sweep": None,
            "documents_current": documents,
            "native_records_current": natives,
            "documents_remaining": documents,
            "native_records_remaining": natives,
        }
    if not state.truncated:
        return {
            "sweep": "complete",
            "documents_current": documents,
            "native_records_current": natives,
            "documents_remaining": 0,
            "native_records_remaining": 0,
        }
    return {
        "sweep": "resuming" if _resumable(state.last_outcome) else "incomplete",
        "documents_current": documents,
        "native_records_current": natives,
        "documents_remaining": max(0, documents - (state.documents or 0)),
        "native_records_remaining": max(0, natives - (state.native_records or 0)),
    }

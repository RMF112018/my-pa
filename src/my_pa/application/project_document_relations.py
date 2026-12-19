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
import time
from collections import Counter
from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, closing
from dataclasses import dataclass, field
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
    NativeSource,
    Relation,
    RelationContext,
    RelationState,
    assemble,
    head_of,
    layout,
    native_relations,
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
RESUMING: Final = "resuming"
UNCHANGED: Final = "unchanged"
FAILED: Final = "failed"
BUDGET: Final = "budget"
#: Whole-pass failures in a row after which the next pass reads only the unit at
#: the cursor; one more failure there and that unit is skipped as unreadable.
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


@dataclass(frozen=True, slots=True)
class _Start:
    """Where a pass's window starts and how it reads."""

    documents: int
    natives: int
    sweep: str
    #: Read only the unit at the cursor (after `MAX_UNIT_FAILURES` failures).
    careful: bool = False
    #: Skip the unit at the cursor as unreadable (its careful pass failed too).
    skip: bool = False


def failures_in_a_row(outcome: str | None) -> int:
    """Whole-pass failures in a row the stored outcome records (`failed`, `failed_xN`)."""
    if outcome == FAILED:
        return 1
    if outcome is not None and outcome.startswith(FAILED + "_x"):
        suffix = outcome[len(FAILED) + 2 :]
        return int(suffix) if suffix.isdigit() else 1
    return 0


def _failed_code(count: int) -> str:
    return FAILED if count <= 1 else f"{FAILED}_x{min(count, 99)}"


def _resumable(outcome: str | None) -> bool:
    return outcome == RESUMING or failures_in_a_row(outcome) > 0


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
        """Failures in a row and, while a sweep is stuck on them, the unit at its cursor."""
        in_a_row = 0 if state is None else failures_in_a_row(state.last_outcome)
        found: dict[str, object] = {"failures_in_a_row": in_a_row, "stuck_at": None}
        if state is None or in_a_row == 0 or not state.truncated:
            return found
        probe = store.probe(principal_id, project_id, window=self._settings.window_key())
        cursor = state.documents or 0
        if cursor < len(probe.documents):
            document = probe.documents[cursor]
            found["stuck_at"] = f"{document.drive_id}/{document.item_id}"
        elif (state.native_records or 0) < len(probe.natives):
            found["stuck_at"] = probe.natives[state.native_records or 0].record_id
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
            except Exception:
                outcome, found = FAILED, Counter({"failed": 1})
                if not dry_run:
                    with self._session() as store:
                        before = store.relation_state(principal_id, project)
                        in_a_row = failures_in_a_row(
                            None if before is None else before.last_outcome
                        )
                        found["failures_in_a_row"] = in_a_row + 1
                        store.record_pass(
                            principal_id,
                            project,
                            now=self._clock(),
                            outcome=_failed_code(in_a_row + 1),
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
                        outcome=UNCHANGED,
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
            start = _resume(state, probe, force=force)
            first_document, first_native, sweep = start.documents, start.natives, start.sweep
            heads: dict[tuple[str, str], DocumentHead] = {}
            by_key = {document.key: document for document in probe.documents}
            with closing(
                store.head_passages(
                    principal_id,
                    project_id,
                    probe.documents,
                    content_keys=probe.content_keys,
                )
            ) as head_stream:
                for key, passages in head_stream:
                    if key in by_key:
                        heads[key] = head_of(by_key[key], passages)
            found_layout = layout(
                project_id,
                probe.documents,
                heads,
                natives=probe.natives,
                activities=store.activity_sources(principal_id, project_id),
                parties=store.known_parties(principal_id, project_id),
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
            if window.unreadable:
                self._unreadable[project_id] = tuple(window.unreadable)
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
            )
            applied = store.apply(principal_id, project_id, derivation, now, coverage=coverage)
            found.update(applied)
            store.record_pass(
                principal_id,
                project_id,
                now=now,
                outcome=outcome,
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

    def _spent(
        self, window: _Window, deadline: float, *, documents: int, natives: int, careful: bool
    ) -> bool:
        """Whether the pass's pacing is spent (never before one unit is scanned)."""
        settings = self._settings
        if window.units == 0:
            return False
        return (
            careful
            or self._monotonic() >= deadline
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
        pass's pacing is spent.

        A unit the rules cannot read (any error while its own text is scanned) is
        named unreadable, counted and moved past; its stored rows keep their state.
        A store or stream error fails the whole pass (`failed`, cursor kept).
        """
        settings = self._settings
        window = _Window(next_document=start.documents, next_native=start.natives)
        careful = start.careful
        documents = probe.documents
        natives = probe.natives
        if start.skip and window.next_document < len(documents):
            # Its careful pass failed too: named unreadable, never read again this sweep.
            skipped = documents[window.next_document]
            window.unreadable.append(f"{skipped.drive_id}/{skipped.item_id}")
            window.next_document += 1
            window.units += 1
            window.counts["units_unreadable"] += 1
        elif start.skip and window.next_native < len(natives):
            window.unreadable.append(natives[window.next_native].record_id or "")
            window.next_native += 1
            window.units += 1
            window.counts["units_unreadable"] += 1
        scanned_documents = 0
        stopped = False
        if window.next_document < len(documents):
            # A careful pass streams only the unit at the cursor, so a failure is its own.
            remaining = documents[window.next_document :][: 1 if careful else None]
            position = {document.key: index for index, document in enumerate(remaining)}
            with closing(
                store.document_passages(
                    principal_id, project_id, remaining, content_keys=probe.content_keys
                )
            ) as stream:
                pending = _Peek(stream)
                for document in remaining:
                    if self._spent(
                        window, deadline, documents=scanned_documents, natives=0, careful=careful
                    ):
                        stopped = True
                        break
                    scan = ContentScan(
                        document, context, scan_chars=settings.max_chars_per_document
                    )
                    broken = False
                    while (head := pending.peek()) is not None and head[0] == document.key:
                        if not broken:
                            try:
                                scan.feed(head[1])
                            except Exception:
                                broken = True
                        pending.next()
                    if (head := pending.peek()) is not None and (
                        position.get(head[0], -1) <= scanned_documents
                    ):
                        # The stream left the probe's order: fail closed, never skip text.
                        raise RuntimeError("passage_order")
                    if not broken:
                        try:
                            relations, counts = scan.finish()
                        except Exception:
                            broken = True
                    if broken:
                        window.unreadable.append(f"{document.drive_id}/{document.item_id}")
                        window.counts["units_unreadable"] += 1
                    else:
                        window.relations.extend(relations)
                        window.counts.update(counts)
                        window.documents.add(document.key)
                    window.chars += scan.chars
                    window.units += 1
                    scanned_documents += 1
                    window.next_document += 1
        if stopped or window.next_document < len(documents) or (careful and window.units):
            return window
        index = window.next_native
        per_kind: Counter[EndpointKind] = Counter()
        while index < len(natives):
            batch = list(natives[index : index + (1 if careful else _NATIVE_FETCH)])
            texts = {
                (n.kind, n.record_id): n
                for n in store.native_texts(principal_id, project_id, batch)
            }
            for native in batch:
                if self._spent(
                    window,
                    deadline,
                    documents=0,
                    natives=per_kind[native.kind],
                    careful=careful,
                ):
                    return window
                key = (native.kind, native.record_id or "")
                source = texts.get(key)
                broken = False
                if source is not None and not broken:
                    try:
                        relations, counts = native_relations(
                            source, context, scan_chars=settings.max_native_chars
                        )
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
    sweep's records the sweep as *dirty* (a digest no probe equals), so the next
    pass after it ends starts a new sweep, and a unit a deletion moved past the
    cursor is read then. After `MAX_UNIT_FAILURES` whole-pass failures in a row
    the pass reads only the unit at the cursor; one more and that unit is skipped
    as unreadable. A rules change, `force` or a state from before WP-PDI-24 start
    a new sweep.
    """
    failures = 0 if state is None else failures_in_a_row(state.last_outcome)
    careful = failures >= MAX_UNIT_FAILURES
    skip = failures > MAX_UNIT_FAILURES
    if (
        force
        or state is None
        or not state.truncated
        or state.rules_version != RULES_VERSION
        or not _resumable(state.last_outcome)
        or state.input_digest is None
    ):
        return _Start(0, 0, probe.digest, careful=careful and not force, skip=skip and not force)
    documents = min(state.documents or 0, len(probe.documents))
    natives = min(state.native_records or 0, len(probe.natives))
    sweep = state.input_digest
    if sweep != probe.digest:
        sweep = _dirty(sweep)
    return _Start(documents, natives, sweep, careful=careful, skip=skip)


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

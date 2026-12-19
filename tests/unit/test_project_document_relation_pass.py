"""WP-PDI-24: the relation pass is complete and resumable (no cut, paced sweeps).

The pass over an in-memory store whose `apply` keeps the persistence rule
(refresh what is derived; make stale what the pass answers for but no longer
derives, or whose endpoint is gone), so a paced sweep can be compared with the
whole derivation. Every name, id and passage here is SYNTHETIC.
"""

from __future__ import annotations

import hashlib
import itertools
from collections import Counter
from collections.abc import Generator, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Final

from my_pa.application import project_document_relations as application
from my_pa.application.project_document_relations import (
    PassReport,
    ProjectDocumentRelationPass,
    RelationSettings,
    StoredOutcome,
)
from my_pa.domain.project_documents.classification import HEAD_PASSAGES, KnownParty, Passage
from my_pa.domain.project_documents.relations import (
    CONTENT_SCAN_CHARS,
    RULES_VERSION,
    ContentScan,
    Coverage,
    Derivation,
    DocumentVersion,
    Endpoint,
    EndpointKind,
    InputProbe,
    NativeSource,
    RelationMethod,
    RelationState,
    RelationType,
    derive,
    head_of,
    layout,
    native_relations,
    relation_id_for,
)

PROJECT: Final = "prj_relationpass00000000000000001"
PRINCIPAL: Final = "prn_relationpass0001"
TEAM: Final = "drive-team"
NOW: Final = datetime(2026, 12, 19, 8, 0, tzinfo=UTC)
TASK: Final = "tsk_" + "a" * 32


def doc(item: str, path: str, *passages: str, web_url: str | None = None) -> DocumentVersion:
    return DocumentVersion(
        drive_id=TEAM,
        item_id=item,
        source_etag=f"etag-{item}",
        library="Team",
        name=path.rsplit("/", 1)[-1],
        path=path,
        web_url=web_url,
        passages=tuple(Passage(n, f"page:{n + 1}", text) for n, text in enumerate(passages)),
    )


#: Past the old per-document cut (200 000 characters): only padding before it.
FILLER: Final = "General notes without any reference. " * 600


def corpus() -> tuple[list[DocumentVersion], list[NativeSource]]:
    long_body = [FILLER] * (CONTENT_SCAN_CHARS // len(FILLER) + 2)
    documents = [
        doc("A", "Team/Drawings/E-101 Lighting Plan.pdf", "Sheet E-101 Lighting"),
        doc("B", "Team/Drawings/E-102 Power Plan.pdf", "Sheet E-102 Power"),
        doc(
            "C",
            "Team/Specs/Electrical Spec.pdf",
            "Electrical specification",
            "Part 1",
            "Part 2",
            *long_body,
            "Coordinate with Sheet E-102 before rough-in.",
        ),
        doc("D", "Team/Memos/Memo.pdf", "Memo", f"Tracks {TASK}."),
        doc("E", "Team/Drawings/E-101 Lighting Plan Rev 2.pdf", "Sheet E-101 Lighting Rev 2"),
    ]
    natives = [
        NativeSource(
            EndpointKind.TASK, TASK, "1", ("x" * 30_000) + " Update E-102 Power Plan.pdf now"
        )
    ]
    return documents, natives


def _bare(document: DocumentVersion) -> DocumentVersion:
    return replace(document, passages=())


@dataclass
class _Row:
    status: str
    source: Endpoint
    target: Endpoint
    method: str


@dataclass
class FakeStore:
    """The store, in memory, with the persistence module's apply and state rules."""

    documents: list[DocumentVersion]
    natives: list[NativeSource]
    parties: list[KnownParty] = field(default_factory=list)
    state: RelationState | None = None
    rows: dict[str, _Row] = field(default_factory=dict)
    members: dict[tuple[str, str, str, str], str] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)
    #: Passages pulled from the stream ahead of the version being scanned.
    pulled: list[tuple[str, str]] = field(default_factory=list)
    coverages: list[Coverage] = field(default_factory=list)

    def registered_projects(self, principal_id: str) -> list[str]:
        return [PROJECT]

    def known_relation_projects(self, principal_id: str) -> list[str]:
        return [] if self.state is None else [PROJECT]

    def probe(self, principal_id: str, project_id: str, *, window: str) -> InputProbe:
        self.calls.append("probe")
        digest = hashlib.sha256(window.encode())
        ordered = sorted(self.documents, key=lambda d: d.key)
        for document in ordered:
            digest.update(repr((document.key, document.source_etag, document.passages)).encode())
        natives = sorted(self.natives, key=lambda n: (n.kind.value, n.record_id))
        for native in natives:
            digest.update(repr((native.kind, native.record_id, native.version)).encode())
        return InputProbe(
            digest=digest.hexdigest(),
            documents=tuple(_bare(d) for d in ordered),
            content_keys=frozenset((*d.key, d.source_etag) for d in ordered if d.passages),
            natives=tuple(n.endpoint() for n in natives),
        )

    def _full(self, key: tuple[str, str]) -> DocumentVersion:
        return next(d for d in self.documents if d.key == key)

    def head_passages(
        self,
        principal_id: str,
        project_id: str,
        documents: Sequence[DocumentVersion],
        *,
        content_keys: frozenset[tuple[str, str, str]],
    ) -> Generator[tuple[tuple[str, str], tuple[Passage, ...]]]:
        self.calls.append("head_passages")
        for document in documents:
            passages = self._full(document.key).passages
            if passages:
                yield document.key, passages[:HEAD_PASSAGES]

    def document_passages(
        self,
        principal_id: str,
        project_id: str,
        documents: Sequence[DocumentVersion],
        *,
        content_keys: frozenset[tuple[str, str, str]],
    ) -> Generator[tuple[tuple[str, str], Passage]]:
        self.calls.append("document_passages")
        for document in documents:
            for passage in self._full(document.key).passages:
                self.pulled.append(document.key)
                yield document.key, passage

    def activity_sources(self, principal_id: str, project_id: str) -> list[NativeSource]:
        return [n for n in self.natives if n.kind is EndpointKind.SCHEDULE_ACTIVITY]

    def native_texts(
        self, principal_id: str, project_id: str, natives: Sequence[Endpoint]
    ) -> list[NativeSource]:
        self.calls.append("native_texts")
        wanted = {(n.kind, n.record_id) for n in natives}
        return [n for n in self.natives if (n.kind, n.record_id) in wanted]

    def known_parties(self, principal_id: str, project_id: str) -> list[KnownParty]:
        return list(self.parties)

    def current_totals(self, principal_id: str, project_id: str) -> tuple[int, int]:
        return len(self.documents), len(self.natives)

    def relation_state(self, principal_id: str, project_id: str) -> RelationState | None:
        return self.state

    def apply(
        self,
        principal_id: str,
        project_id: str,
        derivation: Derivation,
        now: datetime,
        *,
        coverage: Coverage,
    ) -> Counter[str]:
        self.coverages.append(coverage)
        derived = {relation_id_for(project_id, r): r for r in derivation.relations}
        for relation_id, relation in derived.items():
            if relation_id in self.rows and coverage.touches_held(relation.source, relation.target):
                continue  # a held version's rows keep their state
            self.rows[relation_id] = _Row(
                relation.status.value, relation.source, relation.target, relation.method.value
            )
        for relation_id, row in self.rows.items():
            if relation_id in derived or row.status not in ("candidate", "verified"):
                continue
            if (
                coverage.answers_for_row(row.source, row.target, row.method)
                or not coverage.current(row.source)
                or not coverage.current(row.target)
            ):
                row.status = "stale"
        members = {
            (m.family_id, m.drive_id, m.item_id, m.source_etag): m.status.value
            for m in derivation.members
        }
        for key in self.members:
            if key not in members and not coverage.holds(key[1], key[2]):
                self.members[key] = "stale"
        self.members.update(
            {
                key: status
                for key, status in members.items()
                if key not in self.members or not coverage.holds(key[1], key[2])
            }
        )
        return Counter(
            {
                "relations_live": len(self.live()),
                "memberships_live": sum(s != "stale" for s in self.members.values()),
            }
        )

    def live(self) -> set[str]:
        return {k for k, row in self.rows.items() if row.status in ("candidate", "verified")}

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
    ) -> None:
        before = self.state
        if not success:
            if before is None:
                # The real store inserts the row: counted, no success, no cursor.
                self.state = RelationState(
                    project_id=project_id,
                    passes=1,
                    failures=1,
                    last_pass_at=now,
                    last_outcome=outcome,
                    last_success_at=None,
                    rules_version=None,
                    input_digest=None,
                    documents=None,
                    native_records=None,
                    relations=None,
                    memberships=None,
                    truncated=truncated,
                )
                return
            self.state = replace(
                before,
                passes=before.passes + 1,
                failures=before.failures + 1,
                last_pass_at=now,
                last_outcome=outcome,
            )
            return
        self.state = RelationState(
            project_id=project_id,
            passes=(0 if before is None else before.passes) + 1,
            failures=0 if before is None else before.failures,
            last_pass_at=now,
            last_outcome=outcome,
            last_success_at=now,
            rules_version=RULES_VERSION,
            input_digest=input_digest,
            documents=counts.get("documents"),
            native_records=counts.get("native_records"),
            relations=counts.get("relations"),
            memberships=counts.get("memberships"),
            truncated=truncated,
        )


def _pass(
    store: FakeStore, clock: Iterator[float] | None = None, **settings: int
) -> ProjectDocumentRelationPass:
    @contextmanager
    def session() -> Iterator[FakeStore]:
        yield store

    ticks = clock if clock is not None else itertools.repeat(0.0)
    return ProjectDocumentRelationPass(
        session=session,  # type: ignore[arg-type]
        settings=RelationSettings(enabled=True, **settings),  # type: ignore[arg-type]
        clock=lambda: NOW,
        monotonic=lambda: next(ticks),
    )


def _whole() -> set[str]:
    documents, natives = corpus()
    return {relation_id_for(PROJECT, r) for r in derive(PROJECT, documents, natives).relations}


# --- the regression: a partial pass never satisfies the unchanged probe ----------------


def test_a_partial_pass_then_the_same_digest_resumes_never_unchanged() -> None:
    store = FakeStore(*corpus())
    service = _pass(store, max_documents=2)
    first = service.run(PRINCIPAL)
    assert first.outcomes == {PROJECT: "resuming"}
    assert store.state is not None and store.state.truncated
    assert store.state.documents == 2
    digest = store.state.input_digest
    second = service.run(PRINCIPAL)
    assert second.outcomes == {PROJECT: "resuming"}  # not "unchanged"
    assert second.project_counts[PROJECT]["documents_scanned"] == 2
    assert second.project_counts[PROJECT]["sweep_resumed"] == 1
    assert store.state.input_digest == digest  # the sweep's own digest
    third = service.run(PRINCIPAL)
    assert third.outcomes == {PROJECT: "derived"}
    assert not store.state.truncated
    assert store.state.documents == 5 and store.state.native_records == 1
    assert store.live() == _whole()
    assert service.run(PRINCIPAL).outcomes == {PROJECT: "unchanged"}


def test_the_stuck_production_state_resumes_instead_of_unchanged() -> None:
    """The verified production shape: `unchanged`, `truncated`, the same digest."""
    store = FakeStore(*corpus())
    service = _pass(store)
    probe = store.probe(PRINCIPAL, PROJECT, window=service.settings.window_key())
    store.state = RelationState(
        project_id=PROJECT,
        passes=40,
        failures=0,
        last_pass_at=NOW,
        last_outcome="unchanged",
        last_success_at=NOW,
        rules_version=RULES_VERSION,
        input_digest=probe.digest,
        documents=5,
        native_records=1,
        relations=3,
        memberships=2,
        truncated=True,
    )
    report = service.run(PRINCIPAL)
    assert report.outcomes == {PROJECT: "derived"}
    counts = report.project_counts[PROJECT]
    assert counts["documents_scanned"] == 5 and counts["native_records_scanned"] == 1
    assert counts["sweep_restarted"] == 1
    assert store.live() == _whole()


def test_a_failed_pass_keeps_the_cursor() -> None:
    store = FakeStore(*corpus())
    _pass(store, max_documents=2).run(PRINCIPAL)
    assert store.state is not None
    store.record_pass(
        PRINCIPAL,
        PROJECT,
        now=NOW,
        outcome="failed",
        success=False,
        input_digest=None,
        counts={},
        truncated=False,
        duration_ms=1,
    )
    report = _pass(store, max_documents=2).run(PRINCIPAL)
    assert report.project_counts[PROJECT]["documents_scanned"] == 2
    assert store.state.documents == 4


def test_inputs_changing_mid_sweep_finish_the_sweep_then_start_another() -> None:
    store = FakeStore(*corpus())
    service = _pass(store, max_documents=3)
    assert service.run(PRINCIPAL).outcomes == {PROJECT: "resuming"}
    store.documents.append(doc("F", "Team/Memos/Later.pdf", "Later memo"))
    assert service.run(PRINCIPAL).outcomes == {PROJECT: "derived"}
    assert store.state is not None and store.state.documents == 6
    # The sweep is recorded under its starting digest, so the change is swept again.
    again = service.run(PRINCIPAL)
    assert again.outcomes == {PROJECT: "resuming"}
    assert again.project_counts[PROJECT]["documents_scanned"] == 3


# --- no cut: a long version or record settles whole -----------------------------------


def test_a_document_past_the_old_per_document_cut_settles() -> None:
    documents, natives = corpus()
    result = derive(PROJECT, documents, natives)
    found = {
        (r.source.item_id, r.target.item_id, r.method)
        for r in result.relations
        if r.relation_type is RelationType.REFERENCES_DOCUMENT and r.source.item_id == "C"
    }
    assert ("C", "B", RelationMethod.IDENTIFIER_REFERENCE) in found
    assert sum(len(p.text) for p in documents[2].passages) > 200_000


def test_a_long_document_settles_across_paced_passes_with_a_small_window() -> None:
    store = FakeStore(*corpus())
    service = _pass(store, max_total_chars=1, max_chars_per_document=1000)
    outcomes = [service.run(PRINCIPAL).outcomes[PROJECT] for _ in range(6)]
    assert outcomes == ["resuming"] * 5 + ["derived"]  # one unit per pass, none cut
    small = {
        relation_id_for(PROJECT, r) for r in derive(PROJECT, *corpus(), scan_chars=1000).relations
    }
    assert store.live() == small
    assert any(
        r.source.item_id == "C" and r.target.item_id == "B" and r.status == "candidate"
        for r in store.rows.values()
    )


def test_a_native_record_past_the_old_cut_links_from_its_whole_text() -> None:
    documents, natives = corpus()
    found = derive(PROJECT, documents, natives)
    assert any(r.source.record_id == TASK and r.target.item_id == "B" for r in found.relations)


def test_a_native_identifier_past_the_first_window_is_read() -> None:
    documents, _ = corpus()
    context = layout(PROJECT, documents, {d.key: head_of(d, d.passages) for d in documents}).context
    native = NativeSource(EndpointKind.TASK, TASK, "1", ("line\n" * 10_000) + "See Sheet E-102")
    relations, _ = native_relations(native, context, scan_chars=1000)
    (found,) = relations
    assert found.target.item_id == "B"
    assert found.evidence[0]["start"] == native.text.index("Sheet E-102")


# --- bounded memory and time ------------------------------------------------------------


def test_a_content_scan_holds_one_window_never_the_document() -> None:
    documents, _ = corpus()
    context = layout(PROJECT, documents, {d.key: head_of(d, d.passages) for d in documents}).context
    long = documents[2]
    scan = ContentScan(long, context, scan_chars=50_000)
    largest = max(len(p.text) for p in long.passages)
    peak = 0
    for passage in long.passages:
        scan.feed(passage)
        peak = max(peak, scan.held_chars)
    assert peak < 50_000 + largest
    assert scan.chars == sum(len(p.text) for p in long.passages) > 4 * 50_000


def test_the_pass_reads_one_passage_ahead_at_most() -> None:
    store = FakeStore(*corpus())
    seen: list[int] = []
    original = ContentScan.feed

    def feed(scan: ContentScan, passage: Passage) -> None:
        seen.append(len(store.pulled))
        original(scan, passage)

    ContentScan.feed = feed  # type: ignore[method-assign]
    try:
        _pass(store).run(PRINCIPAL)
    finally:
        ContentScan.feed = original  # type: ignore[method-assign]
    assert seen == list(range(1, len(seen) + 1))


def test_every_pacing_stops_a_window_after_at_least_one_unit() -> None:
    for settings in (
        {"max_documents": 1},
        {"max_total_chars": 1},
        {"max_native_per_kind": 1, "max_documents": 10},
    ):
        store = FakeStore(*corpus())
        report = _pass(store, **settings).run(PRINCIPAL)
        assert report.project_counts[PROJECT]["documents_scanned"] >= 1, settings
    store = FakeStore(*corpus())
    clock = itertools.chain([0.0, 0.0, 0.0], itertools.repeat(1000.0))
    report = _pass(store, clock=clock, max_seconds=10).run(PRINCIPAL)
    assert report.outcomes == {PROJECT: "resuming"}
    assert report.project_counts[PROJECT]["documents_scanned"] >= 1


def test_progress_is_counted_and_visible_in_status() -> None:
    store = FakeStore(*corpus())
    service = _pass(store, max_documents=2)
    counts = service.run(PRINCIPAL).project_counts[PROJECT]
    assert counts["documents_settled"] == 2
    assert counts["documents_remaining"] == 3
    assert counts["native_records_remaining"] == 1
    assert counts["passes_remaining"] == 2
    (status,) = service.status(PRINCIPAL)
    assert status["sweep"] == "resuming"
    assert status["documents_remaining"] == 3
    assert status["native_records_remaining"] == 1


def test_rows_outside_the_window_keep_their_state() -> None:
    store = FakeStore(*corpus())
    service = _pass(store)
    service.run(PRINCIPAL)
    before = store.live()
    assert store.state is not None
    store.state = replace(
        store.state, truncated=True, last_outcome="resuming", documents=4, native_records=0
    )
    service.run(PRINCIPAL)
    assert store.live() == before
    (coverage,) = store.coverages[-1:]
    assert coverage.scanned_documents == frozenset({(TEAM, "E")})


def test_a_stream_out_of_the_probe_order_fails_closed_never_skips() -> None:
    class Shuffled(FakeStore):
        def document_passages(
            self,
            principal_id: str,
            project_id: str,
            documents: Sequence[DocumentVersion],
            *,
            content_keys: frozenset[tuple[str, str, str]],
        ) -> Generator[tuple[tuple[str, str], Passage]]:
            for document in reversed(documents):
                for passage in self._full(document.key).passages:
                    yield document.key, passage

    store = Shuffled(*corpus())
    report = _pass(store).run(PRINCIPAL)
    assert report.outcomes == {PROJECT: "failed"}
    assert store.rows == {}
    assert store.state is not None and store.state.failures == 1
    assert store.state.last_success_at is None


# --- review conditions (F1-F4) ------------------------------------------------------------


def _task(n: int) -> NativeSource:
    return NativeSource(EndpointKind.TASK, f"tsk_{n:032x}", "1", f"Task {n}")


def test_documents_arriving_during_the_native_phase_never_restart_the_sweep() -> None:
    documents, _ = corpus()
    store = FakeStore(documents, [_task(n) for n in range(1, 7)])
    service = _pass(store, max_native_per_kind=2)
    outcomes = []
    for n in range(12):
        outcomes.append(service.run(PRINCIPAL).outcomes[PROJECT])
        if outcomes[-1] == "derived":
            break
        store.documents.append(doc(f"Z{n:02d}", f"Team/Later/Memo {n}.pdf", "Later memo"))
    assert outcomes[-1] == "derived", outcomes
    assert store.state is not None and store.state.native_records == 6


def test_more_than_fifty_identifiers_in_one_window_are_all_read() -> None:
    sheets = " ".join(f"Sheet M-{n}" for n in range(101, 161))
    documents, _ = corpus()
    documents.append(
        doc("L", "Team/Specs/Index.pdf", "Index", "Part 1", "Part 2", sheets + " and Sheet E-102")
    )
    native = NativeSource(EndpointKind.TASK, TASK, "1", sheets + " then Sheet E-102")
    result = derive(PROJECT, documents, [native])
    targets = {
        (r.source.item_id or r.source.record_id, r.target.item_id)
        for r in result.relations
        if r.method is RelationMethod.IDENTIFIER_REFERENCE
    }
    assert ("L", "B") in targets
    assert (TASK, "B") in targets


def test_a_deletion_mid_sweep_never_lets_a_skipped_document_go_unread() -> None:
    store = FakeStore(*corpus())
    service = _pass(store, max_documents=2)
    assert service.run(PRINCIPAL).outcomes == {PROJECT: "resuming"}  # A, B
    removed = store.documents.pop(0)  # A: the cursor (2) now points past C
    assert service.run(PRINCIPAL).outcomes == {PROJECT: "derived"}  # D, E, the task
    assert not any(r.source.item_id == "C" for r in store.rows.values())
    store.documents.insert(0, removed)  # the inputs equal the sweep's start again
    outcomes = [service.run(PRINCIPAL).outcomes[PROJECT] for _ in range(3)]
    assert outcomes[0] == "resuming", outcomes  # dirty: never `unchanged`
    assert any(
        r.source.item_id == "C" and r.target.item_id == "B" and r.status == "candidate"
        for r in store.rows.values()
    )


def test_a_unit_the_rules_cannot_read_is_named_and_moved_past() -> None:
    store = FakeStore(*corpus())
    original = ContentScan.finish

    def finish(scan: ContentScan) -> object:
        if scan._document.item_id == "C":
            raise ValueError("synthetic rule failure")
        return original(scan)

    ContentScan.finish = finish  # type: ignore[method-assign,assignment]
    try:
        report = _pass(store).run(PRINCIPAL)
    finally:
        ContentScan.finish = original  # type: ignore[method-assign]
    assert report.outcomes == {PROJECT: "derived"}
    assert report.unreadable == {PROJECT: (f"{TEAM}/C",)}
    assert report.project_counts[PROJECT]["units_unreadable"] == 1
    assert not any(r.source.item_id == "C" for r in store.rows.values())


class Failing(FakeStore):
    """A store whose stream fails while version C's text is read, until mended."""

    broken = True

    def document_passages(
        self,
        principal_id: str,
        project_id: str,
        documents: Sequence[DocumentVersion],
        *,
        content_keys: frozenset[tuple[str, str, str]],
    ) -> Generator[tuple[tuple[str, str], Passage]]:
        for key, passage in super().document_passages(
            principal_id, project_id, documents, content_keys=content_keys
        ):
            if self.broken and key == (TEAM, "C"):
                raise RuntimeError("synthetic store failure")
            yield key, passage


def _until_derived(service: ProjectDocumentRelationPass, passes: int = 40) -> list[PassReport]:
    reports = []
    for _ in range(passes):
        reports.append(service.run(PRINCIPAL))
        if reports[-1].outcomes[PROJECT] == "derived":
            break
    return reports


def test_a_unit_that_always_fails_the_pass_is_isolated_then_skipped() -> None:
    store = Failing(*corpus())
    service = _pass(store)
    reports = []
    stuck: set[object] = set()
    for _ in range(40):
        reports.append(service.run(PRINCIPAL))
        (status,) = service.status(PRINCIPAL)
        stuck.add(status["stuck_at"])
        if reports[-1].outcomes[PROJECT] == "derived":
            break
    assert reports[-1].outcomes == {PROJECT: "derived"}
    skipped = [r.unreadable[PROJECT] for r in reports if PROJECT in r.unreadable]
    assert skipped == [(f"{TEAM}/C",)]
    assert f"{TEAM}/C" in stuck
    assert any((TEAM, "E") in c.scanned_documents for c in store.coverages)
    assert not any((TEAM, "C") in c.scanned_documents for c in store.coverages)
    # A neighbour blamed by the stream's lookahead is read alone, cleared, never skipped.
    assert [r.outcomes[PROJECT] for r in reports].count("failed") >= 4


def test_a_skipped_unit_is_read_again_by_the_next_sweep() -> None:
    """Review probe 2: a skip after failures leaves the sweep dirty, never final."""
    store = Failing(*corpus())
    service = _pass(store)
    assert _until_derived(service)[-1].outcomes == {PROJECT: "derived"}
    store.broken = False  # the cause is gone
    outcomes = [service.run(PRINCIPAL).outcomes[PROJECT] for _ in range(3)]
    assert outcomes[0] != "unchanged", outcomes
    assert any((TEAM, "C") in c.scanned_documents for c in store.coverages), outcomes
    assert outcomes[-1] == "unchanged"


def test_transient_failures_outside_a_unit_never_skip_one() -> None:
    """Review probe 1: probe failures mid-sweep do not count toward any unit."""

    class Blip(FakeStore):
        down = False

        def probe(self, principal_id: str, project_id: str, *, window: str) -> InputProbe:
            if self.down:
                raise RuntimeError("db blip")
            return super().probe(principal_id, project_id, window=window)

    store = Blip(*corpus())
    service = _pass(store, max_documents=2)
    assert service.run(PRINCIPAL).outcomes == {PROJECT: "resuming"}
    store.down = True
    for _ in range(5):
        assert service.run(PRINCIPAL).outcomes == {PROJECT: "failed"}
    store.down = False
    report = service.run(PRINCIPAL)
    assert not report.unreadable, report.unreadable
    assert report.outcomes == {PROJECT: "resuming"}
    (status,) = service.status(PRINCIPAL)
    assert status["unit_failures"] == 0 and status["stuck_at"] is None


def test_a_version_whose_head_breaks_is_named_and_the_sweep_goes_on() -> None:
    """Review probe 3: one version's head error neither fails nor stalls the pass."""
    original = application.head_of

    def head_of(document: DocumentVersion, passages: Sequence[Passage]) -> object:
        if document.item_id == "C":
            raise ValueError("synthetic head failure")
        return original(document, passages)

    application.head_of = head_of  # type: ignore[assignment]
    try:
        store = FakeStore(*corpus())
        report = _pass(store).run(PRINCIPAL)
    finally:
        application.head_of = original
    # A rule error is caught where it happens: the heads are read once, not halved.
    assert store.calls.count("head_passages") == 1
    assert report.outcomes == {PROJECT: "derived"}
    assert report.unreadable == {PROJECT: (f"{TEAM}/C",)}
    assert report.project_counts[PROJECT]["units_unreadable"] == 1
    (status,) = _pass(store).status(PRINCIPAL)
    assert status["units_unreadable"] == 1


def test_a_version_that_breaks_the_layout_is_left_out_and_named() -> None:
    original = application.layout

    def layout(
        project_id: str, documents: Sequence[DocumentVersion], *a: object, **k: object
    ) -> object:
        if any(document.item_id == "D" for document in documents):
            raise ValueError("synthetic layout failure")
        return original(project_id, documents, *a, **k)  # type: ignore[arg-type]

    application.layout = layout  # type: ignore[assignment]
    try:
        store = FakeStore(*corpus())
        report = _pass(store).run(PRINCIPAL)
    finally:
        application.layout = original
    assert report.outcomes == {PROJECT: "derived"}
    assert report.unreadable == {PROJECT: (f"{TEAM}/D",)}


def test_a_failing_unit_is_skipped_by_its_id_never_by_its_position() -> None:
    store = Failing(*corpus())
    service = _pass(store)
    for _ in range(10):
        service.run(PRINCIPAL)
        if StoredOutcome.parse(store.state and store.state.last_outcome).unit_failures > 3:
            break
    else:
        raise AssertionError("the single-unit read never failed")
    # The next pass would skip C; it is gone, so the unit at the cursor is another.
    store.documents = [d for d in store.documents if d.item_id != "C"]
    report = service.run(PRINCIPAL)
    assert not report.unreadable, report.unreadable
    assert report.outcomes == {PROJECT: "derived"}
    assert any((TEAM, "D") in c.scanned_documents for c in store.coverages)


def test_rule_errors_stay_counted_for_the_sweep() -> None:
    store = FakeStore(*corpus())
    original = ContentScan.finish

    def finish(scan: ContentScan) -> object:
        if scan._document.item_id == "C":
            raise ValueError("synthetic rule failure")
        return original(scan)

    ContentScan.finish = finish  # type: ignore[method-assign,assignment]
    try:
        service = _pass(store)
        outcomes = [service.run(PRINCIPAL).outcomes[PROJECT] for _ in range(2)]
    finally:
        ContentScan.finish = original  # type: ignore[method-assign]
    # Deterministic under these rules: not re-swept, but visible.
    assert outcomes == ["derived", "unchanged"]
    (status,) = service.status(PRINCIPAL)
    assert status["units_unreadable"] == 1


# --- review round 3 (liveness, final gaps, heads) ------------------------------------------


class BatchFailing(FakeStore):
    """The store fails any read that includes version D (alone too while `alone`)."""

    alone = True

    def document_passages(
        self,
        principal_id: str,
        project_id: str,
        documents: Sequence[DocumentVersion],
        *,
        content_keys: frozenset[tuple[str, str, str]],
    ) -> Generator[tuple[tuple[str, str], Passage]]:
        if any(d.item_id == "D" for d in documents) and (self.alone or len(documents) > 1):
            raise RuntimeError("the batch query fails because of D")
        yield from super().document_passages(
            principal_id, project_id, documents, content_keys=content_keys
        )


def _deep_corpus() -> tuple[list[DocumentVersion], list[NativeSource]]:
    documents, natives = corpus()
    extra = [doc(f"A{n:02d}", f"Team/Early/Memo {n}.pdf", f"Memo {n}") for n in range(30)]
    return sorted([*extra, *documents], key=lambda d: (d.drive_id, d.item_id)), natives


def test_a_batch_failure_is_traced_to_its_unit_in_bounded_passes() -> None:
    """Review round 3 (1): blamed first on the unit being read, a batch failure is
    traced by reading one unit per stream; the culprit is found and skipped."""
    store = BatchFailing(*_deep_corpus())
    reports = _until_derived(_pass(store))
    assert reports[-1].outcomes == {PROJECT: "derived"}
    assert len(reports) <= 8, [r.outcomes[PROJECT] for r in reports]
    skipped = [r.unreadable[PROJECT] for r in reports if PROJECT in r.unreadable]
    assert skipped == [(f"{TEAM}/D",)]
    scanned = set().union(*(c.scanned_documents for c in store.coverages))
    assert {d.key for d in store.documents} - scanned == {(TEAM, "D")}


def test_a_failure_only_a_batch_causes_never_skips_a_unit() -> None:
    store = BatchFailing(*_deep_corpus())
    store.alone = False
    reports = _until_derived(_pass(store))
    assert [r.outcomes[PROJECT] for r in reports] == ["failed", "derived"]
    assert not any(r.unreadable for r in reports)


def test_a_unit_skipped_by_two_sweeps_is_a_final_counted_gap() -> None:
    """Review round 3 (2): retried once by the next sweep, then final until the
    inputs change (no endless re-sweeps)."""
    store = Failing(*corpus())
    service = _pass(store)
    assert _until_derived(service)[-1].outcomes == {PROJECT: "derived"}  # sweep 1: dirty
    assert _until_derived(service)[-1].outcomes == {PROJECT: "derived"}  # sweep 2: final
    outcomes = [service.run(PRINCIPAL).outcomes[PROJECT] for _ in range(3)]
    assert outcomes == ["unchanged"] * 3
    (status,) = service.status(PRINCIPAL)
    assert status["units_unreadable"] == 1
    # An input change starts a sweep that tries C again.
    store.documents.append(doc("Z", "Team/Later/Memo.pdf", "Later memo"))
    retried = _until_derived(service)
    assert retried[0].outcomes == {PROJECT: "failed"}
    assert retried[-1].outcomes == {PROJECT: "derived"}
    assert [service.run(PRINCIPAL).outcomes[PROJECT] for _ in range(2)] == ["unchanged"] * 2


def test_a_head_the_store_cannot_read_is_named_and_the_pass_goes_on() -> None:
    """Review round 3 (3): a head stream failure is traced to its version by
    halving, in the same pass."""

    class HeadFailing(FakeStore):
        def head_passages(
            self,
            principal_id: str,
            project_id: str,
            documents: Sequence[DocumentVersion],
            *,
            content_keys: frozenset[tuple[str, str, str]],
        ) -> Generator[tuple[tuple[str, str], tuple[Passage, ...]]]:
            for key, passages in super().head_passages(
                principal_id, project_id, documents, content_keys=content_keys
            ):
                if key == (TEAM, "C"):
                    raise RuntimeError("synthetic head stream failure")
                yield key, passages

    store = HeadFailing(*corpus())
    report = _pass(store).run(PRINCIPAL)
    assert report.outcomes == {PROJECT: "derived"}
    assert report.unreadable == {PROJECT: (f"{TEAM}/C",)}
    assert (TEAM, "C") in store.coverages[-1].scanned_documents  # its content is read
    (status,) = _pass(store).status(PRINCIPAL)
    assert status["units_unreadable"] == 1


def test_a_native_batch_failure_is_traced_to_its_record() -> None:
    bad = _task(3).record_id

    class NativeFailing(FakeStore):
        def native_texts(
            self, principal_id: str, project_id: str, natives: Sequence[Endpoint]
        ) -> list[NativeSource]:
            if any(n.record_id == bad for n in natives):
                raise RuntimeError("the batch query fails because of task 3")
            return super().native_texts(principal_id, project_id, natives)

    documents, _ = corpus()
    store = NativeFailing(documents, [_task(n) for n in range(1, 7)])
    reports = _until_derived(_pass(store))
    assert reports[-1].outcomes == {PROJECT: "derived"}
    skipped = [r.unreadable[PROJECT] for r in reports if PROJECT in r.unreadable]
    assert skipped == [(bad,)]
    assert len(reports) <= 8


def test_a_mended_unit_that_breaks_again_is_retried_before_its_gap_is_final() -> None:
    store = Failing(*corpus())
    service = _pass(store)
    _until_derived(service)  # C skipped; the sweep is dirty
    store.broken = False
    _until_derived(service)  # C read: the skip is forgotten
    store.broken = True
    store.documents.append(doc("Z", "Team/Later/Memo.pdf", "Later memo"))
    assert _until_derived(service)[-1].outcomes == {PROJECT: "derived"}
    # Skipped once again after being read: retried by one more sweep, not final.
    assert service.run(PRINCIPAL).outcomes[PROJECT] != "unchanged"


# --- review round 4 (heads lost to the store) ----------------------------------------------


class HeadBlips(FakeStore):
    """Any head read that includes version C fails while `down`."""

    down = False
    head_reads = 0

    def head_passages(
        self,
        principal_id: str,
        project_id: str,
        documents: Sequence[DocumentVersion],
        *,
        content_keys: frozenset[tuple[str, str, str]],
    ) -> Generator[tuple[tuple[str, str], tuple[Passage, ...]]]:
        self.head_reads += 1
        if self.down and any(d.item_id == "C" for d in documents):
            raise RuntimeError("head blip")
        yield from super().head_passages(
            principal_id, project_id, documents, content_keys=content_keys
        )


def _statuses(store: FakeStore) -> dict[str, str]:
    """Live or stale per stored row (and membership)."""
    found = {key: "stale" if row.status == "stale" else "live" for key, row in store.rows.items()}
    found.update({str(key): status for key, status in store.members.items()})
    return found


def test_a_head_lost_on_a_final_pass_is_read_again_and_keeps_its_rows() -> None:
    """Review round 4 (1): a held head neither stales its version's rows nor
    settles the sweep; the next pass reads it again."""
    store = HeadBlips(*corpus())
    service = _pass(store)
    assert service.run(PRINCIPAL).outcomes == {PROJECT: "derived"}
    before = _statuses(store)
    touching_c = {
        key
        for key, row in store.rows.items()
        if (TEAM, "C") in {(e.drive_id, e.item_id) for e in (row.source, row.target)}
    }
    assert touching_c
    store.down = True
    assert service.run(PRINCIPAL, force=True).outcomes == {PROJECT: "derived"}
    assert _statuses(store) == before  # nothing staled for the lost head
    store.down = False
    outcomes = [service.run(PRINCIPAL).outcomes[PROJECT] for _ in range(2)]
    assert outcomes[0] == "derived", outcomes  # the head is read again
    assert outcomes[1] == "unchanged"
    assert {k: v for k, v in _statuses(store).items() if k in touching_c} == {
        k: before[k] for k in touching_c
    }
    code = StoredOutcome.parse(store.state and store.state.last_outcome)
    assert code.heads_unreadable == 0
    assert code.held is None  # read again: a later loss is retried once more


def test_a_head_lost_by_two_sweeps_is_a_final_gap() -> None:
    store = HeadBlips(*corpus())
    store.down = True
    service = _pass(store)
    outcomes = [service.run(PRINCIPAL).outcomes[PROJECT] for _ in range(4)]
    assert outcomes == ["derived", "derived", "unchanged", "unchanged"]
    (status,) = service.status(PRINCIPAL)
    assert status["units_unreadable"] == 1


def test_a_store_wide_head_failure_fails_the_pass_and_keeps_everything() -> None:
    """Review round 4 (2): no pass without heads; nothing staled; cursor kept."""

    class NoHeads(FakeStore):
        head_reads = 0

        def head_passages(
            self,
            principal_id: str,
            project_id: str,
            documents: Sequence[DocumentVersion],
            *,
            content_keys: frozenset[tuple[str, str, str]],
        ) -> Generator[tuple[tuple[str, str], tuple[Passage, ...]]]:
            self.head_reads += 1
            raise RuntimeError("the store is down")
            yield from ()

    documents, natives = _deep_corpus()
    healthy = FakeStore(documents, natives)
    _pass(healthy, max_documents=10).run(PRINCIPAL)
    store = NoHeads(documents, natives)
    store.rows, store.members, store.state = healthy.rows, healthy.members, healthy.state
    before, cursor = _statuses(store), store.state and store.state.documents
    report = _pass(store, max_documents=10).run(PRINCIPAL)
    assert report.outcomes == {PROJECT: "failed"}
    assert _statuses(store) == before
    assert store.state is not None and store.state.documents == cursor
    # Halving stops once more heads fail than bad rows explain: bounded reads.
    assert store.head_reads <= 2 * (application.MAX_HELD_HEADS + 1) + len(documents).bit_length()


def test_halving_heads_stops_when_the_pass_is_out_of_time() -> None:
    store = HeadBlips(*corpus())
    store.down = True
    # Started at 0, the deadline is 300: the first head read is already past it.
    report = _pass(store, clock=iter([0.0, 0.0, 0.0, 500.0, 500.0, 500.0, 500.0])).run(PRINCIPAL)
    assert report.outcomes == {PROJECT: "failed"}
    assert store.head_reads == 1


def test_the_fake_store_keeps_a_held_versions_memberships() -> None:
    """The fake mirrors the real store's rule (the database tier proves the SQL)."""
    store = FakeStore(*corpus())
    _pass(store).run(PRINCIPAL)
    before = dict(store.members)
    assert any(key[2] == "A" for key in before)
    keys = frozenset(d.key for d in store.documents)
    store.apply(
        PRINCIPAL,
        PROJECT,
        Derivation(relations=(), members=(), counts={}),
        NOW,
        coverage=Coverage(documents=keys, scanned_documents=keys, held=frozenset({(TEAM, "A")})),
    )
    assert {k: v for k, v in store.members.items() if k[2] == "A"} == {
        k: v for k, v in before.items() if k[2] == "A"
    }
    assert all(v == "stale" for k, v in store.members.items() if k[2] != "A")


# --- review round 5 (bad heads that become siblings, separate memories) ---------------------


class BadHeads(FakeStore):
    """Any head read that includes one of `bad` fails (a bad row, every time)."""

    bad: frozenset[str] = frozenset()

    def head_passages(
        self,
        principal_id: str,
        project_id: str,
        documents: Sequence[DocumentVersion],
        *,
        content_keys: frozenset[tuple[str, str, str]],
    ) -> Generator[tuple[tuple[str, str], tuple[Passage, ...]]]:
        if any(d.item_id in self.bad for d in documents):
            raise RuntimeError("bad row")
        yield from super().head_passages(
            principal_id, project_id, documents, content_keys=content_keys
        )


def _bad_heads(*items: str, documents: list[DocumentVersion] | None = None) -> BadHeads:
    corpus_documents, natives = corpus()
    store = BadHeads(documents if documents is not None else corpus_documents, natives)
    store.bad = frozenset(items)
    return store


def test_two_bad_heads_that_are_siblings_are_held_not_a_store_fault() -> None:
    """Review round 5 (1): adjacent bad versions are held; the project settles."""
    store = _bad_heads("A", "B")
    service = _pass(store)
    outcomes = [service.run(PRINCIPAL).outcomes[PROJECT] for _ in range(4)]
    assert outcomes == ["derived", "derived", "unchanged", "unchanged"]
    (report,) = [service.run(PRINCIPAL, force=True)]
    assert set(report.unreadable[PROJECT]) == {f"{TEAM}/A", f"{TEAM}/B"}


def test_two_bad_heads_apart_are_held() -> None:
    store = _bad_heads("A", "E")
    report = _pass(store).run(PRINCIPAL)
    assert report.outcomes == {PROJECT: "derived"}
    assert set(report.unreadable[PROJECT]) == {f"{TEAM}/A", f"{TEAM}/E"}


def test_most_heads_failing_is_a_store_fault() -> None:
    store = _bad_heads("A", "B", "C", "D", "E")
    before = _statuses(store)
    assert _pass(store).run(PRINCIPAL).outcomes == {PROJECT: "failed"}
    assert _statuses(store) == before


def test_a_one_version_project_holds_its_failing_head() -> None:
    """Decided: with one (or two) versions a bad row and a store fault look alike;
    the head is held (rows keep their state, retried by the next sweep)."""
    documents, _ = corpus()
    store = _bad_heads("A", documents=documents[:1])
    report = _pass(store).run(PRINCIPAL)
    assert report.outcomes == {PROJECT: "derived"}
    assert report.unreadable == {PROJECT: (f"{TEAM}/A",)}


def test_a_skipped_unit_and_a_held_head_both_settle() -> None:
    """Review round 5 (2): separate memories, so neither re-sweeps forever."""

    class Both(Failing):
        def head_passages(
            self,
            principal_id: str,
            project_id: str,
            documents: Sequence[DocumentVersion],
            *,
            content_keys: frozenset[tuple[str, str, str]],
        ) -> Generator[tuple[tuple[str, str], tuple[Passage, ...]]]:
            if any(d.item_id == "A" for d in documents):
                raise RuntimeError("bad head row")
            yield from super().head_passages(
                principal_id, project_id, documents, content_keys=content_keys
            )

    store = Both(*corpus())
    service = _pass(store)
    outcomes = [service.run(PRINCIPAL).outcomes[PROJECT] for _ in range(40)]
    assert outcomes[-3:] == ["unchanged"] * 3, outcomes
    code = StoredOutcome.parse(store.state and store.state.last_outcome)
    assert code.skipped is not None and code.held is not None


# --- review round 6 (store-wide heads visible, held-set memory) -----------------------------


def test_a_store_wide_head_fault_is_visible_as_its_own_cause() -> None:
    """Review round 6 (1): 3 of 5 heads failing is named, counted and in status."""
    store = _bad_heads("A", "C", "E")
    service = _pass(store)
    report = service.run(PRINCIPAL)
    assert report.outcomes == {PROJECT: "failed"}
    assert report.counts["heads_store_wide"] == 1
    assert report.project_counts[PROJECT]["heads_held"] == 3
    assert set(report.unreadable[PROJECT]) == {f"{TEAM}/A", f"{TEAM}/C", f"{TEAM}/E"}
    (status,) = service.status(PRINCIPAL)
    assert status["heads_store_wide"] is True
    assert StoredOutcome.parse(str(status["last_outcome"])).heads_unreadable == 3


def test_nine_bad_heads_name_at_most_eight() -> None:
    documents, natives = _deep_corpus()
    store = BadHeads(documents, natives)
    store.bad = frozenset(d.item_id for d in documents[:9])
    service = _pass(store)
    report = service.run(PRINCIPAL)
    assert report.outcomes == {PROJECT: "failed"}
    assert report.project_counts[PROJECT]["heads_held"] == 9
    assert len(report.unreadable[PROJECT]) == application.MAX_HELD_HEADS
    (status,) = service.status(PRINCIPAL)
    assert status["heads_store_wide"] is True


def test_an_ordinary_failure_is_not_a_store_wide_head_fault() -> None:
    store = Failing(*corpus())
    service = _pass(store)
    assert service.run(PRINCIPAL).outcomes == {PROJECT: "failed"}
    (status,) = service.status(PRINCIPAL)
    assert status["heads_store_wide"] is False


def test_a_newly_held_head_gets_its_retry_sweep() -> None:
    """Review round 6 (3): {A} settled, then {A, B}: dirty first, final after."""
    store = _bad_heads("A")
    service = _pass(store)
    assert [service.run(PRINCIPAL).outcomes[PROJECT] for _ in range(3)] == [
        "derived",
        "derived",
        "unchanged",
    ]
    store.bad = frozenset({"A", "B"})
    store.documents.append(doc("Z", "Team/Later/Memo.pdf", "Later memo"))
    outcomes = [service.run(PRINCIPAL).outcomes[PROJECT] for _ in range(3)]
    assert outcomes == ["derived", "derived", "unchanged"], outcomes

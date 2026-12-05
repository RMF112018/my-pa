"""WP-LMR-1: the index sweep's bounds and failure handling, over in-memory fakes.

The database tests prove the sweep against real rows; these prove what a fake can
show faster: the fair share between kinds, the item and time budgets, the skip
when the model is asleep, the stop when it goes away mid-pass, and that a bad
answer or an empty text is not retried in a hot loop. Every text is synthetic.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime

from my_pa.application.embedding_sweep import IndexBudget, IndexSweep
from my_pa.contracts.local_model import (
    EmbedRequest,
    EmbedResult,
    JudgeRequest,
    JudgeResult,
    LocalModelBadOutput,
    LocalModelUnavailable,
)
from my_pa.domain.search.semantic_sources import (
    CHUNKING_VERSION,
    LOCAL_ONLY_GATED_KINDS,
    Chunk,
    SemanticSourceKind,
    SourceDocument,
)

NOW = datetime(2026, 12, 5, tzinfo=UTC)
MODEL = "embedder:test"
PRINCIPAL = "prn_sweepunit0001"


class _Repository:
    """An in-memory index and source set, keyed by kind."""

    def __init__(self, sources: dict[SemanticSourceKind, dict[str, tuple[str, str]]]) -> None:
        #: kind -> source id -> (version, text)
        self.sources = sources
        #: (kind, source id) -> (version, chunking version, chunk count)
        self.index: dict[tuple[SemanticSourceKind, str], tuple[str, str, int]] = {}
        #: Every kind whose sources were listed or loaded.
        self.read_kinds: set[SemanticSourceKind] = set()

    def current_sources(self, principal_id: str, kind: SemanticSourceKind) -> list[tuple[str, str]]:
        self.read_kinds.add(kind)
        return [(sid, version) for sid, (version, _) in self.sources.get(kind, {}).items()]

    def load_sources(
        self, principal_id: str, kind: SemanticSourceKind, source_ids: Sequence[str]
    ) -> list[SourceDocument]:
        self.read_kinds.add(kind)
        found = self.sources.get(kind, {})
        return [
            SourceDocument(
                kind=kind,
                source_id=sid,
                source_version=found[sid][0],
                title=None,
                body=found[sid][1],
                derived=False,
            )
            for sid in source_ids
            if sid in found
        ]

    def indexed_versions(
        self, principal_id: str, kind: SemanticSourceKind, model: str
    ) -> dict[str, set[tuple[str, str]]]:
        return {
            sid: {(version, chunking)}
            for (k, sid), (version, chunking, _) in self.index.items()
            if k is kind
        }

    def delete_sources(
        self, principal_id: str, kind: SemanticSourceKind, model: str, source_ids: Sequence[str]
    ) -> int:
        removed = 0
        for sid in source_ids:
            entry = self.index.pop((kind, sid), None)
            removed += entry[2] if entry else 0
        return removed

    def delete_kind(self, principal_id: str, kind: SemanticSourceKind) -> int:
        gone = [key for key in self.index if key[0] is kind]
        return sum(self.index.pop(key)[2] for key in gone)

    def replace_source(
        self,
        principal_id: str,
        document: SourceDocument,
        pieces: Sequence[Chunk],
        vectors: Sequence[Sequence[float]],
        *,
        model: str,
        chunking_version: str,
        at: datetime,
    ) -> int:
        assert len(pieces) == len(vectors)
        self.index.pop((document.kind, document.source_id), None)
        if pieces:
            self.index[(document.kind, document.source_id)] = (
                document.source_version,
                chunking_version,
                len(pieces),
            )
        return len(pieces)


class _Model:
    def __init__(self, *, up: bool = True, fail_after: int | None = None) -> None:
        self.up = up
        self.calls = 0
        self.fail_after = fail_after
        self.bad_texts: set[str] = set()

    def available(self) -> bool:
        return self.up

    def embed(self, request: EmbedRequest) -> EmbedResult:
        self.calls += 1
        if self.fail_after is not None and self.calls > self.fail_after:
            raise LocalModelUnavailable("unreachable")
        if self.bad_texts & set(request.texts):
            raise LocalModelBadOutput("embed_vector_malformed")
        return EmbedResult(
            vectors=tuple((1.0, 0.0) for _ in request.texts),
            model=MODEL,
            dims=2,
            truncated=tuple(False for _ in request.texts),
        )

    def judge(self, request: JudgeRequest) -> JudgeResult:  # pragma: no cover - unused
        raise AssertionError


def _sweep(
    repository: _Repository, model: _Model, *, index_captures: bool = False, **budget: float
) -> IndexSweep:
    @contextmanager
    def session() -> Iterator[_Repository]:
        yield repository

    return IndexSweep(
        session=session,
        model=model,
        model_name=MODEL,
        budget=IndexBudget(**budget),  # type: ignore[arg-type]
        clock=lambda: NOW,
        index_captures=index_captures,
    )


def _tasks(count: int, prefix: str = "t") -> dict[str, tuple[str, str]]:
    return {f"{prefix}{n:04d}": ("1", f"Task text {n}") for n in range(count)}


def test_an_asleep_model_is_a_counted_skip_that_reads_nothing() -> None:
    repository = _Repository({SemanticSourceKind.TASK: _tasks(3)})
    report = _sweep(repository, _Model(up=False)).sweep(PRINCIPAL)
    assert report.counts == {"skipped_unavailable": 1}
    assert repository.index == {}


def test_a_pass_indexes_what_is_pending_and_a_second_pass_finds_nothing() -> None:
    repository = _Repository({SemanticSourceKind.TASK: _tasks(3)})
    sweep = _sweep(repository, _Model())
    first = sweep.sweep(PRINCIPAL)
    assert first.counts == {"sources_pending": 3, "sources_indexed": 3, "chunks_written": 3}
    assert first.model == MODEL and first.chunking_version == CHUNKING_VERSION
    assert sweep.sweep(PRINCIPAL).counts == {}


def test_the_item_budget_is_shared_fairly_between_kinds_then_left_over() -> None:
    repository = _Repository(
        {
            SemanticSourceKind.COMMUNICATION_MESSAGE: _tasks(50, "m"),
            SemanticSourceKind.TASK: _tasks(2),
        }
    )
    report = _sweep(repository, _Model(), max_items=20).sweep(PRINCIPAL)
    kinds = [kind for kind, _ in repository.index]
    assert kinds.count(SemanticSourceKind.TASK) == 2  # the small kind is not starved
    assert kinds.count(SemanticSourceKind.COMMUNICATION_MESSAGE) == 18
    assert report.counts["budget_exhausted"] == 1


def test_the_time_budget_ends_a_pass() -> None:
    repository = _Repository({SemanticSourceKind.TASK: _tasks(100)})
    ticks = iter(range(0, 10_000, 30))
    sweep = IndexSweep(
        session=lambda: _session(repository),
        model=_Model(),
        model_name=MODEL,
        budget=IndexBudget(max_items=1000, max_seconds=50),
        clock=lambda: NOW,
        monotonic=lambda: float(next(ticks)),
    )
    report = sweep.sweep(PRINCIPAL)
    assert report.counts["budget_exhausted"] == 1
    assert 0 < len(repository.index) < 100


@contextmanager
def _session(repository: _Repository) -> Iterator[_Repository]:
    yield repository


def test_a_model_that_goes_away_mid_pass_stops_the_pass() -> None:
    repository = _Repository({SemanticSourceKind.TASK: _tasks(100)})
    report = _sweep(repository, _Model(fail_after=1)).sweep(PRINCIPAL)
    assert report.counts["model_unavailable"] == 1
    assert len(repository.index) == 16  # the first batch only


def test_a_new_version_replaces_and_a_vanished_source_is_removed() -> None:
    repository = _Repository({SemanticSourceKind.TASK: _tasks(2)})
    sweep = _sweep(repository, _Model())
    sweep.sweep(PRINCIPAL)
    repository.sources[SemanticSourceKind.TASK] = {"t0000": ("2", "Changed")}
    report = sweep.sweep(PRINCIPAL)
    assert report.counts["sources_removed"] == 1
    assert report.counts["sources_indexed"] == 1
    assert repository.index == {(SemanticSourceKind.TASK, "t0000"): ("2", CHUNKING_VERSION, 1)}


def test_a_bad_answer_and_an_empty_text_are_not_retried_by_the_same_process() -> None:
    repository = _Repository(
        {SemanticSourceKind.TASK: {"bad": ("1", "poison"), "empty": ("1", "   ")}}
    )
    model = _Model()
    model.bad_texts.add("poison")
    sweep = _sweep(repository, model)
    first = sweep.sweep(PRINCIPAL)
    assert first.counts["batches_bad_output"] == 1
    # The batch held both, so the empty one is skipped with it; neither returns.
    assert sweep.sweep(PRINCIPAL).counts == {}


def test_an_empty_text_is_remembered_and_its_old_rows_are_removed() -> None:
    repository = _Repository({SemanticSourceKind.TASK: {"t": ("1", "Words")}})
    sweep = _sweep(repository, _Model())
    sweep.sweep(PRINCIPAL)
    repository.sources[SemanticSourceKind.TASK] = {"t": ("2", "  ")}
    report = sweep.sweep(PRINCIPAL)
    assert report.counts["sources_empty"] == 1
    assert repository.index == {}
    assert sweep.sweep(PRINCIPAL).counts == {}


def _with_gated_rows(repository: _Repository) -> None:
    repository.index[(SemanticSourceKind.CAPTURE, "c_old")] = ("1", CHUNKING_VERSION, 2)
    repository.index[(SemanticSourceKind.KNOWLEDGE_ASSERTION, "k_old")] = ("1", CHUNKING_VERSION, 1)


def test_gated_kinds_are_neither_read_nor_embedded_and_are_deleted_by_default() -> None:
    repository = _Repository(
        {
            SemanticSourceKind.CAPTURE: {"c1": ("1", "Private capture")},
            SemanticSourceKind.KNOWLEDGE_ASSERTION: {"k1": ("1", "An assertion")},
            SemanticSourceKind.TASK: _tasks(1),
        }
    )
    _with_gated_rows(repository)
    model = _Model()
    report = _sweep(repository, model).sweep(PRINCIPAL)
    assert report.counts["gated_chunks_removed"] == 3
    assert report.counts["sources_indexed"] == 1
    assert set(repository.index) == {(SemanticSourceKind.TASK, "t0000")}
    assert repository.read_kinds.isdisjoint(LOCAL_ONLY_GATED_KINDS)


def test_gated_rows_are_deleted_even_while_the_model_is_asleep() -> None:
    repository = _Repository({})
    _with_gated_rows(repository)
    report = _sweep(repository, _Model(up=False)).sweep(PRINCIPAL)
    assert report.counts == {"gated_chunks_removed": 3, "skipped_unavailable": 1}
    assert repository.index == {}


def test_with_the_gate_on_captures_and_assertions_are_indexed() -> None:
    repository = _Repository(
        {
            SemanticSourceKind.CAPTURE: {"c1": ("1", "Private capture")},
            SemanticSourceKind.KNOWLEDGE_ASSERTION: {"k1": ("1", "An assertion")},
        }
    )
    report = _sweep(repository, _Model(), index_captures=True).sweep(PRINCIPAL)
    assert "gated_chunks_removed" not in report.counts
    assert set(repository.index) == {
        (SemanticSourceKind.CAPTURE, "c1"),
        (SemanticSourceKind.KNOWLEDGE_ASSERTION, "k1"),
    }

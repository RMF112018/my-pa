"""The index sweep: keep the shared vector index current for one Principal (WP-LMR-1).

One bounded pass, run by the cycle worker on its own interval. For every indexed
source kind (`domain.search.semantic_sources.INDEXED_KINDS`) it:

1. reads the identifiers and current versions of the Principal's sources, and what the
   index holds for that kind under the configured model;
2. removes the rows of every source that has vanished (deleted, superseded out of
   being current, or no longer eligible);
3. lists the sources whose current version, or the chunking version, is not indexed,
   newest first.

Then it indexes within its budget: each kind first gets a fair share of
`max_items` sources, and whatever is left goes to the kinds still waiting, in order.
A source is chunked, its chunks' vectors fetched from the local model in batches,
and its rows replaced in one transaction per batch, which deletes the source's
older version under the same model. A pass stops early when `max_seconds` has
passed, and stops at once when the model becomes unreachable: everything not yet
written is simply still pending next time.

**Never fails a cycle.** The model asleep or unreachable (`available()` false, or
`LocalModelUnavailable` mid-pass) is a counted skip. A batch the model answers badly
is counted and left out of this process's later passes (it is retried after a
restart), so one poisoned text cannot spin a pass. A source whose text is empty has
its rows removed and is remembered the same way.

**Owner-gated kinds.** `LOCAL_ONLY_GATED_KINDS` (capture records and knowledge assertions,
open decision P00-OD-006) are indexed only with `index_captures`. Without it, every
pass -- even one the model is asleep for -- deletes whatever the index holds for
them (`gated_chunks_removed`) and reads none of their sources.

Counts are closed names and integers; nothing here logs, and no text, identifier or
vector leaves this module except into the repository.
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Protocol

from my_pa.contracts.local_model import (
    EmbedRequest,
    LocalModelBadOutput,
    LocalModelPort,
    LocalModelUnavailable,
)
from my_pa.domain.common.time import utc_now
from my_pa.domain.search.semantic_sources import (
    CHUNKING_VERSION,
    INDEXED_KINDS,
    LOCAL_ONLY_GATED_KINDS,
    Chunk,
    SemanticSourceKind,
    SourceDocument,
    document_chunks,
)

__all__ = [
    "DOCUMENT_BATCH",
    "TEXT_BATCH",
    "IndexBudget",
    "IndexSweep",
    "IndexSweepReport",
]

#: Sources loaded and written per transaction.
DOCUMENT_BATCH: Final = 16
#: Texts per call to the model.
TEXT_BATCH: Final = 32
#: Why the sweep asks for vectors (a closed word for the adapter's counts).
_PURPOSE: Final = "index"


class _ChunkRepository(Protocol):
    """The slice of `infrastructure.persistence.embedding_chunks.SqlChunkRepository` used."""

    def current_sources(
        self, principal_id: str, kind: SemanticSourceKind
    ) -> list[tuple[str, str]]: ...

    def load_sources(
        self, principal_id: str, kind: SemanticSourceKind, source_ids: Sequence[str]
    ) -> list[SourceDocument]: ...

    def indexed_versions(
        self, principal_id: str, kind: SemanticSourceKind, model: str
    ) -> dict[str, set[tuple[str, str]]]: ...

    def delete_sources(
        self, principal_id: str, kind: SemanticSourceKind, model: str, source_ids: Sequence[str]
    ) -> int: ...

    def delete_kind(self, principal_id: str, kind: SemanticSourceKind) -> int: ...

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
    ) -> int: ...


@dataclass(frozen=True, slots=True)
class IndexBudget:
    """How much one pass may do: sources indexed and wall-clock seconds."""

    max_items: int = 2000
    max_seconds: float = 120.0

    def __post_init__(self) -> None:
        if self.max_items < 1 or self.max_seconds <= 0:
            raise ValueError("an index budget is positive")


@dataclass(frozen=True, slots=True)
class IndexSweepReport:
    """What one pass did, as closed count names (never an identifier or any text)."""

    model: str
    chunking_version: str
    counts: Mapping[str, int]


class _PassEndedError(Exception):
    """The pass ends here: the model went away, or the budget ran out."""


class IndexSweep:
    """Keeps `embedding_chunks` current for one Principal, one bounded pass at a time."""

    def __init__(
        self,
        *,
        session: Callable[[], AbstractContextManager[_ChunkRepository]],
        model: LocalModelPort,
        model_name: str,
        budget: IndexBudget | None = None,
        clock: Callable[[], datetime] = utc_now,
        monotonic: Callable[[], float] = time.monotonic,
        index_captures: bool = False,
    ) -> None:
        self._session = session
        self._model = model
        self._model_name = model_name
        self._budget = budget or IndexBudget()
        self._clock = clock
        self._monotonic = monotonic
        #: The kinds this sweep indexes; the owner-gated ones only when opted in.
        self._kinds = tuple(
            kind for kind in INDEXED_KINDS if index_captures or kind not in LOCAL_ONLY_GATED_KINDS
        )
        #: The kinds whose rows every pass removes, because their gate is off.
        self._gated = tuple(kind for kind in INDEXED_KINDS if kind not in self._kinds)
        #: Source versions this process will not try again: empty text or a bad answer.
        self._skip: set[tuple[SemanticSourceKind, str, str]] = set()

    def sweep(self, principal_id: str) -> IndexSweepReport:
        counts: Counter[str] = Counter()
        if self._gated:
            with self._session() as repository:
                for kind in self._gated:
                    counts["gated_chunks_removed"] += repository.delete_kind(principal_id, kind)
        if not self._model.available():
            counts["skipped_unavailable"] += 1
            return self._report(counts)
        deadline = self._monotonic() + self._budget.max_seconds
        plans = [(kind, self._plan(principal_id, kind, counts)) for kind in self._kinds]
        remaining = self._budget.max_items
        waiting = sum(1 for _, todo in plans if todo)
        share = max(1, remaining // waiting) if waiting else 0
        try:
            for round_cap in (share, remaining):
                for kind, todo in plans:
                    take = min(len(todo), round_cap, remaining)
                    if take <= 0:
                        continue
                    batch, todo[:] = todo[:take], todo[take:]
                    remaining -= self._index(principal_id, kind, batch, deadline, counts)
            if any(todo for _, todo in plans):
                counts["budget_exhausted"] += 1
        except _PassEndedError as stop:
            counts[str(stop)] += 1
        return self._report(counts)

    def _report(self, counts: Counter[str]) -> IndexSweepReport:
        return IndexSweepReport(
            model=self._model_name,
            chunking_version=CHUNKING_VERSION,
            counts={name: count for name, count in sorted(counts.items()) if count},
        )

    def _plan(
        self, principal_id: str, kind: SemanticSourceKind, counts: Counter[str]
    ) -> list[tuple[str, str]]:
        """Remove what vanished; return the `(source_id, version)` pairs still to index."""
        with self._session() as repository:
            current = repository.current_sources(principal_id, kind)
            indexed = repository.indexed_versions(principal_id, kind, self._model_name)
            live = {source_id for source_id, _ in current}
            vanished = sorted(set(indexed) - live)
            if vanished:
                counts["sources_removed"] += len(vanished)
                counts["chunks_removed"] += repository.delete_sources(
                    principal_id, kind, self._model_name, vanished
                )
        todo = [
            (source_id, version)
            for source_id, version in current
            if (version, CHUNKING_VERSION) not in indexed.get(source_id, set())
            and (kind, source_id, version) not in self._skip
        ]
        counts["sources_pending"] += len(todo)
        return todo

    def _index(
        self,
        principal_id: str,
        kind: SemanticSourceKind,
        todo: Sequence[tuple[str, str]],
        deadline: float,
        counts: Counter[str],
    ) -> int:
        """Index `todo` in batches; returns how many sources were handled."""
        handled = 0
        for start in range(0, len(todo), DOCUMENT_BATCH):
            if self._monotonic() >= deadline:
                raise _PassEndedError("budget_exhausted")
            batch = todo[start : start + DOCUMENT_BATCH]
            with self._session() as repository:
                documents = repository.load_sources(
                    principal_id, kind, [source_id for source_id, _ in batch]
                )
            pieces = {document.source_id: document_chunks(document) for document in documents}
            texts = [piece.text for document in documents for piece in pieces[document.source_id]]
            try:
                vectors = self._vectors(texts, counts)
            except LocalModelBadOutput:
                counts["batches_bad_output"] += 1
                self._skip.update((kind, d.source_id, d.source_version) for d in documents)
                handled += len(batch)
                continue
            at = self._clock()
            offset = 0
            with self._session() as repository:
                for document in documents:
                    own = pieces[document.source_id]
                    written = repository.replace_source(
                        principal_id,
                        document,
                        own,
                        vectors[offset : offset + len(own)],
                        model=self._model_name,
                        chunking_version=CHUNKING_VERSION,
                        at=at,
                    )
                    offset += len(own)
                    if own:
                        counts["sources_indexed"] += 1
                        counts["chunks_written"] += written
                    else:
                        counts["sources_empty"] += 1
                        self._skip.add((kind, document.source_id, document.source_version))
            handled += len(batch)
        return handled

    def _vectors(self, texts: Sequence[str], counts: Counter[str]) -> list[tuple[float, ...]]:
        vectors: list[tuple[float, ...]] = []
        for start in range(0, len(texts), TEXT_BATCH):
            try:
                result = self._model.embed(
                    EmbedRequest(texts=tuple(texts[start : start + TEXT_BATCH]), purpose=_PURPOSE)
                )
            except LocalModelUnavailable:
                raise _PassEndedError("model_unavailable") from None
            counts["texts_truncated"] += sum(result.truncated)
            vectors.extend(result.vectors)
        return vectors

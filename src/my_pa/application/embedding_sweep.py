"""The index sweep: keep the shared vector index current for one Principal (WP-LMR-1).

One bounded pass, run by the cycle worker on its own interval.

**Cleanup needs no model, so it runs first, even while the model is asleep:**

1. the owner-gated kinds' rows go while their gate is off (`gated_chunks_removed`);
2. rows under any model other than the configured one go
   (`stale_model_chunks_removed`): `nearest` filters by model, so they are dead weight;
3. for every indexed kind, the rows of every source that vanished (deleted,
   superseded out of being current, or no longer eligible) go under every model
   (`sources_removed`, `chunks_removed`), and the sources whose current version, or
   the chunking version, is not indexed are listed, newest first.

Then, only if the model answers its probe, it indexes within its budget: each kind
first gets a fair share of `max_items` sources, and whatever is left goes to the
kinds still waiting, in order. A source is chunked, its chunks' vectors fetched in
batches, and its rows replaced in one transaction per batch, which deletes the
source's older version. A pass stops when `max_seconds` has passed (checked before
every model call, and each call's own timeout is at most the time left, so an
in-flight call never outlives the budget: a call cut short by it ends the pass as
`budget_exhausted` and skips nothing), and stops at once when the model is asleep:
everything not yet written is simply still pending next time.

**One bad input never stalls the index.** When a call fails, a fresh (uncached) probe
decides: the model down ends the pass (`model_unavailable`); the model up means the
failure belongs to some input, so the document batch is halved until each failing
source stands alone, and only that source is skipped (`sources_failed`, plus
`failed.<reason code>`). A skipped source, like one whose text is empty, is left
out of this process's later passes (it is retried after a restart).

**Owner-gated kinds.** `LOCAL_ONLY_GATED_KINDS` (capture records and knowledge
assertions, P00-OD-006) are indexed only with `index_captures`; without it they are
never read, and step 1 deletes them. `purge_gated_kinds` is the same deletion for the
cycles plane to run while the sweep itself is switched off.

**Kinds with their own step** (WP-PDI-4). `OWN_STEP_KINDS` are never read by the
shared sweep. Their own step composes a sweep with `kinds` naming them: its
stale-model cleanup then touches only those kinds, it purges no gated kind, and
with `reuse_identical` it copies the stored vector of a chunk of exactly the same
text (same Principal, kind and model) instead of asking the model again
(`chunks_reused`), and removes vanished sources only after indexing, so a source
whose eTag moved over identical bytes reuses its predecessor's vectors. A
`max_chars` budget bounds the text sent to the model per pass (the embed API
reports no tokens; characters are the bound).

Counts are closed names and integers; nothing here logs, and no text, identifier or
vector leaves this module except into the repository.
"""

from __future__ import annotations

import hashlib
import re
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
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
    OWN_STEP_KINDS,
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
    "gated_kinds",
    "purge_gated_kinds",
    "round_robin",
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
        self,
        principal_id: str,
        kind: SemanticSourceKind,
        model: str | None,
        source_ids: Sequence[str],
    ) -> int: ...

    def delete_kind(self, principal_id: str, kind: SemanticSourceKind) -> int: ...

    def delete_other_models(
        self,
        principal_id: str,
        model: str,
        *,
        kinds: Sequence[SemanticSourceKind] | None = None,
    ) -> int: ...

    def vectors_for_digests(
        self, principal_id: str, kind: SemanticSourceKind, model: str, digests: Sequence[str]
    ) -> dict[str, tuple[float, ...]]: ...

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
    """How much one pass may do: sources indexed, wall-clock seconds and (optionally)
    characters sent to the model."""

    max_items: int = 2000
    max_seconds: float = 120.0
    max_chars: int | None = None

    def __post_init__(self) -> None:
        if self.max_items < 1 or self.max_seconds <= 0:
            raise ValueError("an index budget is positive")
        if self.max_chars is not None and self.max_chars < 1:
            raise ValueError("an index budget is positive")


@dataclass(frozen=True, slots=True)
class IndexSweepReport:
    """What one pass did, as closed count names (never an identifier or any text)."""

    model: str
    chunking_version: str
    counts: Mapping[str, int]
    #: With a `group_of`, each group's own source counts (`sources_pending`,
    #: `sources_indexed`, `sources_empty`, `sources_failed`, `sources_removed`).
    groups: Mapping[str, Mapping[str, int]] = field(default_factory=dict)


class _PassEndedError(Exception):
    """The pass ends here: the model went away, or the budget ran out."""


class _OverBudgetError(Exception):
    """These texts would take the pass past its character budget."""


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
        kinds: Sequence[SemanticSourceKind] | None = None,
        reuse_identical: bool = False,
        group_of: Callable[[str], str] | None = None,
    ) -> None:
        self._session = session
        self._model = model
        self._model_name = model_name
        self._budget = budget or IndexBudget()
        self._clock = clock
        self._monotonic = monotonic
        #: The kinds this sweep indexes; the owner-gated ones only when opted in.
        #: Without `kinds`, every indexed kind but those with their own step.
        named = kinds is not None
        candidates = (
            tuple(kinds)
            if kinds is not None
            else tuple(kind for kind in INDEXED_KINDS if kind not in OWN_STEP_KINDS)
        )
        if any(kind not in INDEXED_KINDS for kind in candidates):
            raise ValueError("a swept kind is indexed")
        self._kinds = tuple(
            kind for kind in candidates if index_captures or kind not in LOCAL_ONLY_GATED_KINDS
        )
        #: The kinds whose rows every pass removes, because their gate is off (the
        #: shared sweep only; a sweep of named kinds touches no other kind).
        self._gated = () if named else gated_kinds(index_captures=index_captures)
        #: The kinds whose stale-model rows this sweep removes (`None`: every kind).
        self._own_kinds: tuple[SemanticSourceKind, ...] | None = self._kinds if named else None
        self._reuse = reuse_identical
        #: With a source id's group (a PDI project), pending sources are taken
        #: round-robin across groups, and each group's counts are reported.
        self._group_of = group_of
        self._groups: dict[str, Counter[str]] = {}
        #: Characters sent to the model in the current pass (the `max_chars` budget).
        self._chars = 0
        #: Source versions this process will not try again: empty text or a bad answer.
        self._skip: set[tuple[SemanticSourceKind, str, str]] = set()

    def sweep(self, principal_id: str) -> IndexSweepReport:
        counts: Counter[str] = Counter()
        self._chars = 0
        self._groups = {}
        # Cleanup first: none of it needs the model, so an asleep Mac never leaves
        # gated, stale-model, vanished or superseded rows behind.
        with self._session() as repository:
            counts["gated_chunks_removed"] += _purge_gated(repository, principal_id, self._gated)
            counts["stale_model_chunks_removed"] += (
                repository.delete_other_models(principal_id, self._model_name)
                if self._own_kinds is None
                else repository.delete_other_models(
                    principal_id, self._model_name, kinds=self._own_kinds
                )
            )
        vanished: dict[SemanticSourceKind, list[str]] = {}
        plans = [(kind, self._plan(principal_id, kind, counts, vanished)) for kind in self._kinds]
        try:
            self._run(principal_id, plans, counts)
        finally:
            # With reuse, vanished rows go only after indexing (their vectors may be
            # reused); always, even when the model is asleep or the pass fails.
            self._remove_vanished(principal_id, vanished, counts)
        return self._report(counts)

    def _run(
        self,
        principal_id: str,
        plans: list[tuple[SemanticSourceKind, list[tuple[str, str]]]],
        counts: Counter[str],
    ) -> None:
        if not any(todo for _, todo in plans):
            return  # nothing to embed: never touch the model (not even its probe)
        if not self._model.available():
            counts["skipped_unavailable"] += 1
            return
        deadline = self._monotonic() + self._budget.max_seconds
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

    def _report(self, counts: Counter[str]) -> IndexSweepReport:
        return IndexSweepReport(
            model=self._model_name,
            chunking_version=CHUNKING_VERSION,
            counts={name: count for name, count in sorted(counts.items()) if count},
            groups={
                group: {name: count for name, count in sorted(own.items()) if count}
                for group, own in sorted(self._groups.items())
            },
        )

    def _tally(self, source_id: str, name: str, count: int = 1) -> None:
        if self._group_of is not None:
            self._groups.setdefault(self._group_of(source_id), Counter())[name] += count

    def _round_robin(self, todo: list[tuple[str, str]]) -> list[tuple[str, str]]:
        return todo if self._group_of is None else round_robin(todo, self._group_of)

    def _plan(
        self,
        principal_id: str,
        kind: SemanticSourceKind,
        counts: Counter[str],
        later: dict[SemanticSourceKind, list[str]],
    ) -> list[tuple[str, str]]:
        """Remove what vanished; return the `(source_id, version)` pairs still to index.

        A source that vanished (deleted, superseded out of being current, or no longer
        eligible) loses its rows under every model, not only the configured one;
        with `reuse_identical` that happens after indexing (`later`).
        """
        with self._session() as repository:
            current = repository.current_sources(principal_id, kind)
            indexed = repository.indexed_versions(principal_id, kind, self._model_name)
            live = {source_id for source_id, _ in current}
            vanished = sorted(set(indexed) - live)
            if vanished and self._reuse:
                later[kind] = vanished
            elif vanished:
                counts["sources_removed"] += len(vanished)
                for source_id in vanished:
                    self._tally(source_id, "sources_removed")
                counts["chunks_removed"] += repository.delete_sources(
                    principal_id, kind, None, vanished
                )
        todo = [
            (source_id, version)
            for source_id, version in current
            if (version, CHUNKING_VERSION) not in indexed.get(source_id, set())
            and (kind, source_id, version) not in self._skip
        ]
        counts["sources_pending"] += len(todo)
        for source_id, _ in todo:
            self._tally(source_id, "sources_pending")
        return self._round_robin(todo)

    def _remove_vanished(
        self,
        principal_id: str,
        vanished: Mapping[SemanticSourceKind, Sequence[str]],
        counts: Counter[str],
    ) -> None:
        for kind, source_ids in vanished.items():
            with self._session() as repository:
                counts["sources_removed"] += len(source_ids)
                for source_id in source_ids:
                    self._tally(source_id, "sources_removed")
                counts["chunks_removed"] += repository.delete_sources(
                    principal_id, kind, None, source_ids
                )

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
            self._embed_and_write(principal_id, kind, documents, deadline, counts)
            handled += len(batch)
        return handled

    def _embed_and_write(
        self,
        principal_id: str,
        kind: SemanticSourceKind,
        documents: Sequence[SourceDocument],
        deadline: float,
        counts: Counter[str],
        *,
        force: bool = False,
    ) -> None:
        """Embed and write `documents`; on a failed answer, bisect to the failing source.

        The model asleep (a fresh probe says so) ends the pass. Otherwise the failure
        belongs to some input: the group is halved until each failing source stands
        alone, and that source alone is skipped (`sources_failed`, with its reason
        code), so one poisoned text never stalls the kinds behind it.

        With a character budget, texts that would pass it are never sent: the group
        is halved down to one source, and one source that does not fit ends the
        pass (`budget_exhausted`) -- unless nothing was sent yet this pass, when
        it alone is sent (`force`), so a source larger than the whole budget is
        still indexed, by itself, once.
        """
        if not documents:
            return
        pieces = {document.source_id: document_chunks(document) for document in documents}
        texts = [piece.text for document in documents for piece in pieces[document.source_id]]
        try:
            vectors = self._vectors_reusing(
                principal_id, kind, texts, deadline, counts, force=force
            )
        except _OverBudgetError:
            if len(documents) > 1:
                middle = len(documents) // 2
                self._embed_and_write(principal_id, kind, documents[:middle], deadline, counts)
                self._embed_and_write(principal_id, kind, documents[middle:], deadline, counts)
                return
            if self._chars:
                raise _PassEndedError("budget_exhausted") from None
            self._embed_and_write(principal_id, kind, documents, deadline, counts, force=True)
            return
        except (LocalModelUnavailable, LocalModelBadOutput) as error:
            if isinstance(error, LocalModelUnavailable) and not self._model.available(fresh=True):
                raise _PassEndedError("model_unavailable") from None
            if len(documents) == 1:
                [document] = documents
                counts["sources_failed"] += 1
                self._tally(document.source_id, "sources_failed")
                counts[f"failed.{_reason(error)}"] += 1
                self._skip.add((kind, document.source_id, document.source_version))
                return
            middle = len(documents) // 2
            self._embed_and_write(principal_id, kind, documents[:middle], deadline, counts)
            self._embed_and_write(principal_id, kind, documents[middle:], deadline, counts)
            return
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
                    self._tally(document.source_id, "sources_indexed")
                    counts["chunks_written"] += written
                else:
                    counts["sources_empty"] += 1
                    self._tally(document.source_id, "sources_empty")
                    self._skip.add((kind, document.source_id, document.source_version))

    def _vectors_reusing(
        self,
        principal_id: str,
        kind: SemanticSourceKind,
        texts: Sequence[str],
        deadline: float,
        counts: Counter[str],
        *,
        force: bool = False,
    ) -> list[tuple[float, ...]]:
        """The vectors of `texts`: reused by exact text digest where allowed, else embedded."""
        if not self._reuse or not texts:
            return self._vectors(texts, deadline, counts, force=force)
        digests = [text_sha256(text) for text in texts]
        with self._session() as repository:
            stored = repository.vectors_for_digests(principal_id, kind, self._model_name, digests)
        missing = [
            text for text, digest in zip(texts, digests, strict=True) if digest not in stored
        ]
        fresh = iter(self._vectors(missing, deadline, counts, force=force))
        counts["chunks_reused"] += len(texts) - len(missing)
        return [stored[digest] if digest in stored else next(fresh) for digest in digests]

    def _vectors(
        self,
        texts: Sequence[str],
        deadline: float,
        counts: Counter[str],
        *,
        force: bool = False,
    ) -> list[tuple[float, ...]]:
        vectors: list[tuple[float, ...]] = []
        budget = self._budget.max_chars
        if (
            budget is not None
            and not force
            and self._chars + sum(len(text) for text in texts) > budget
        ):
            # Checked for the whole group before any of it is sent, so no batch
            # takes the pass past its character budget (`_embed_and_write`).
            raise _OverBudgetError
        for start in range(0, len(texts), TEXT_BATCH):
            # Before every call, the first of a group too (a bisected group calls
            # again): no call starts once the pass's time is spent, and the call's
            # own timeout is at most the time left (WP-PDI-13).
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                raise _PassEndedError("budget_exhausted")
            self._chars += sum(len(text) for text in texts[start : start + TEXT_BATCH])
            try:
                result = self._model.embed(
                    EmbedRequest(
                        texts=tuple(texts[start : start + TEXT_BATCH]),
                        purpose=_PURPOSE,
                        timeout_s=remaining,
                    )
                )
            except LocalModelUnavailable:
                if self._monotonic() >= deadline:
                    # Cut short by the pass's own budget: not the input's fault and
                    # not the model's, so nothing is skipped; the rest waits.
                    raise _PassEndedError("budget_exhausted") from None
                raise
            counts["texts_truncated"] += sum(result.truncated)
            counts["texts_token_truncated"] += result.token_truncated
            vectors.extend(result.vectors)
        return vectors


#: A failure's reason code as a count name: the adapter's closed codes, else its type.
_REASON: Final = re.compile(r"^[a-z0-9_]{1,48}$")


def round_robin(
    todo: Sequence[tuple[str, str]], group_of: Callable[[str], str]
) -> list[tuple[str, str]]:
    """`todo` interleaved one source per group in turn, groups in sorted order."""
    queues: dict[str, list[tuple[str, str]]] = {}
    for pair in todo:
        queues.setdefault(group_of(pair[0]), []).append(pair)
    ordered = [queues[group] for group in sorted(queues)]
    return [
        queue[turn]
        for turn in range(max((len(queue) for queue in ordered), default=0))
        for queue in ordered
        if turn < len(queue)
    ]


def text_sha256(text: str) -> str:
    """The SHA-256 of an exact chunk text, lowercase hex (the stored `text_digest`)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _reason(error: Exception) -> str:
    code = str(error)
    return code if _REASON.match(code) else type(error).__name__.lower()


def _purge_gated(
    repository: _ChunkRepository, principal_id: str, kinds: Sequence[SemanticSourceKind]
) -> int:
    return sum(repository.delete_kind(principal_id, kind) for kind in kinds)


def gated_kinds(*, index_captures: bool) -> tuple[SemanticSourceKind, ...]:
    """The indexed kinds whose rows must not exist while the capture gate is as given."""
    return () if index_captures else tuple(k for k in INDEXED_KINDS if k in LOCAL_ONLY_GATED_KINDS)


def purge_gated_kinds(
    session: Callable[[], AbstractContextManager[_ChunkRepository]], principal_id: str
) -> IndexSweepReport:
    """Delete every gated kind's rows without the model (the index switched off).

    The cycles plane runs this whenever the capture gate is off but the sweep itself
    is not composed, so turning the feature off never leaves gated rows behind.
    """
    with session() as repository:
        removed = _purge_gated(repository, principal_id, gated_kinds(index_captures=False))
    counts = {"gated_chunks_removed": removed} if removed else {}
    return IndexSweepReport(model="", chunking_version=CHUNKING_VERSION, counts=counts)

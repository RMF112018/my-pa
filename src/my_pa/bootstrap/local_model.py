"""Composition of the local-model runtime and the index sweep (WP-LMR-1).

The only place that chooses the local-model adapter: the cycles plane asks for the
sweep here when `MY_PA_LOCAL_MODEL_ENABLED` is on, and nothing else constructs one.
Each sweep transaction is one `engine.begin()` over `SqlChunkRepository`; the sweep
writes no audit row (it is a derived index, like the ingestion poll's own writes).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager

from sqlalchemy import Engine

from my_pa.application.embedding_sweep import (
    IndexBudget,
    IndexSweep,
    IndexSweepReport,
    purge_gated_kinds,
)
from my_pa.bootstrap.settings import Settings
from my_pa.infrastructure.local_model.ollama import OllamaLocalModel
from my_pa.infrastructure.persistence.embedding_chunks import SqlChunkRepository

__all__ = ["gated_purge", "index_sweep", "local_model"]


def local_model(settings: Settings) -> OllamaLocalModel:
    """The owner's local model runtime, from validated settings."""
    return OllamaLocalModel(
        base_url=settings.local_model_url,
        embed_model=settings.local_model_embed_model,
        judge_model=settings.local_model_judge_model,
        judge_think=settings.local_model_judge_think,
        timeout_s=float(settings.local_model_timeout_s),
    )


def _sessions(engine: Engine) -> Callable[[], AbstractContextManager[SqlChunkRepository]]:
    @contextmanager
    def session() -> Iterator[SqlChunkRepository]:
        with engine.begin() as connection:
            yield SqlChunkRepository(connection)

    return session


def gated_purge(engine: Engine) -> Callable[[str], IndexSweepReport]:
    """The model-free deletion of the owner-gated kinds' rows, for a switched-off index."""
    session = _sessions(engine)
    return lambda principal_id: purge_gated_kinds(session, principal_id)


def index_sweep(settings: Settings, engine: Engine) -> IndexSweep:
    """The index sweep over `engine`, bounded by the configured budget."""
    session = _sessions(engine)
    return IndexSweep(
        session=session,
        model=local_model(settings),
        model_name=settings.local_model_embed_model,
        budget=IndexBudget(
            max_items=settings.local_model_index_max_items,
            max_seconds=float(settings.local_model_index_max_seconds),
        ),
        index_captures=settings.local_model_index_captures,
    )

"""Composition of the local-model runtime, the index sweep and the index read (WP-LMR).

The only place that chooses the local-model adapter: the cycles plane asks for the
sweep here when `MY_PA_LOCAL_MODEL_ENABLED` is on, and the gateway asks for the
model and the read-only index (`knowledge.semantic_search`, WP-LMR-2) under the same
switch; nothing else constructs one.
Each sweep transaction is one `engine.begin()` over `SqlChunkRepository`; the sweep
writes no audit row (it is a derived index, like the ingestion poll's own writes).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import Engine
from sqlalchemy.engine import Connection

from my_pa.application.constraint_semantic_signals import (
    ConstraintReviewPlan,
    ConstraintReviewSeed,
    SemanticSignalBudget,
    SemanticSignalSweep,
)
from my_pa.application.embedding_sweep import (
    IndexBudget,
    IndexSweep,
    IndexSweepReport,
    purge_gated_kinds,
)
from my_pa.application.prep_extraction import PrepExtractionBudget, PrepExtractionSweep
from my_pa.application.prep_grading import PrepGradingBudget, PrepGradingSweep
from my_pa.application.prep_lessons import (
    LessonPolicy,
    PrepLessonsBudget,
    PrepLessonsSweep,
    lesson_policy,
)
from my_pa.bootstrap.settings import Settings
from my_pa.contracts.ports import AuditSink, UnitOfWork
from my_pa.domain.audit.events import AuditEvent
from my_pa.domain.common.time import utc_now
from my_pa.domain.meeting.prep_lessons import RevertThresholds
from my_pa.domain.meeting.prep_plan import parse_daily_window
from my_pa.infrastructure.local_model.ollama import OllamaLocalModel
from my_pa.infrastructure.persistence.constraint_signals import SqlSemanticSignalStore
from my_pa.infrastructure.persistence.embedding_chunks import SqlChunkRepository
from my_pa.infrastructure.persistence.unit_of_work import SqlAlchemyUnitOfWork

__all__ = [
    "gated_purge",
    "index_reader",
    "index_sweep",
    "local_model",
    "pdi_semantic_composed",
    "prep_extraction_sweep",
    "prep_grading_sweep",
    "prep_lesson_policy",
    "prep_lessons_sweep",
    "semantic_signal_sweep",
]


def local_model(settings: Settings, *, for_queries: bool = False) -> OllamaLocalModel:
    """The owner's local model runtime, from validated settings.

    `for_queries` (WP-LMR-2, `knowledge.semantic_search`) bounds each call by the
    short query deadline instead of the sweep's.
    """
    timeout = (
        settings.local_model_query_timeout_s if for_queries else settings.local_model_timeout_s
    )
    return OllamaLocalModel(
        base_url=settings.local_model_url,
        embed_model=settings.local_model_embed_model,
        judge_model=settings.local_model_judge_model,
        judge_think=settings.local_model_judge_think,
        timeout_s=float(timeout),
        embed_num_ctx=settings.local_model_embed_num_ctx or None,
        # Sweeps only: an interactive query keeps the runtime's default residency
        # and is never refused for the Mac being busy.
        keep_alive_s=None if for_queries else settings.local_model_keep_alive_seconds or None,
        capacity_url=None if for_queries else settings.local_model_capacity_url or None,
    )


def pdi_semantic_composed(settings: Settings, *, restricted: bool = False) -> bool:
    """WP-PDI-4: whether semantic passage scoring and its index step are composed.

    Only with `MY_PA_PDI_SEMANTIC_ENABLED` and the local model on, and never in a
    restricted composition (an injected MCP data engine holds no privilege on
    the vector index). The gateway and the worker both decide by this.
    """
    return settings.pdi_semantic_enabled and settings.local_model_enabled and not restricted


def _sessions(engine: Engine) -> Callable[[], AbstractContextManager[SqlChunkRepository]]:
    @contextmanager
    def session() -> Iterator[SqlChunkRepository]:
        with engine.begin() as connection:
            yield SqlChunkRepository(connection)

    return session


def index_reader(engine: Engine) -> Callable[[], AbstractContextManager[SqlChunkRepository]]:
    """WP-LMR-2: the index for `knowledge.semantic_search`, one read-only transaction each."""

    @contextmanager
    def session() -> Iterator[SqlChunkRepository]:
        with engine.connect() as connection, connection.begin():
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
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


class _SemanticSession:
    """WP-LMR-3: the signal store and the index over one transaction."""

    def __init__(self, connection: Connection) -> None:
        self.signals = SqlSemanticSignalStore(connection)
        self.index = SqlChunkRepository(connection)


def semantic_signal_sweep(
    settings: Settings,
    engine: Engine,
    *,
    resolve_constraint_review: (
        Callable[[ConstraintReviewSeed, float], ConstraintReviewPlan | None] | None
    ) = None,
) -> SemanticSignalSweep:
    """WP-LMR-3: the semantic constraint signals pass, bounded by its own budget.

    Like the index sweep, it writes no audit row: its signals are pointers a person
    reviews through `constraint_signals.review`, which is audited. The optional
    owner-approved resolver is supplied explicitly by the caller.
    """

    @contextmanager
    def session() -> Iterator[_SemanticSession]:
        with engine.begin() as connection:
            yield _SemanticSession(connection)

    return SemanticSignalSweep(
        session=session,
        model=local_model(settings),
        embed_model=settings.local_model_embed_model,
        judge_model=settings.local_model_judge_model,
        budget=SemanticSignalBudget(
            max_messages=settings.constraint_semantic_signals_max_messages,
            max_seconds=float(settings.constraint_semantic_signals_max_seconds),
        ),
        max_projects=settings.constraint_semantic_signals_max_projects,
        min_score=settings.constraint_semantic_signals_min_score,
        resolve_constraint_review=resolve_constraint_review,
    )


class _ExtractionWritesNoAudit(AuditSink):
    """The audit sink of an extraction transaction: it refuses (a derived cache)."""

    def record(self, event: AuditEvent) -> None:
        raise RuntimeError("a prep extraction transaction writes no audit event")


def _extraction_unit_of_work(engine: Engine) -> Callable[[], UnitOfWork]:
    audit = _ExtractionWritesNoAudit()
    return lambda: SqlAlchemyUnitOfWork(engine, audit=audit)


def prep_extraction_sweep(settings: Settings, engine: Engine) -> PrepExtractionSweep:
    """PREPLOOP WP3: the `prep_extraction` pass over `engine`, under the configured budget.

    The judge runs under the sweep's own timeout (`MY_PA_LOCAL_MODEL_TIMEOUT_S`),
    never the query deadline; each read and the ledger insert is one plain
    transaction that writes no audit row (a derived cache, like the index).
    """
    return PrepExtractionSweep(
        unit_of_work=_extraction_unit_of_work(engine),
        model=local_model(settings),
        judge_model=settings.local_model_judge_model,
        budget=PrepExtractionBudget(
            max_calls=settings.prep_extraction_max_calls,
            daytime_max_calls=settings.prep_extraction_daytime_max_calls,
            max_seconds=float(settings.prep_extraction_max_seconds),
            max_attempts=settings.prep_extraction_max_attempts,
            gave_up_retry_hours=settings.prep_extraction_gave_up_retry_hours,
            horizon_days=settings.prep_extraction_horizon_days,
            window=parse_daily_window(settings.prep_extraction_window),
            zone=ZoneInfo(settings.prep_extraction_timezone),
        ),
        clock=utc_now,
    )


def prep_grading_sweep(settings: Settings, engine: Engine) -> PrepGradingSweep:
    """PREPLOOP WP4: the `prep_grading` pass over `engine`, under the configured budget.

    It shares the off-hours window and zone of `prep_extraction`; each read and
    each grade insert is one plain transaction that writes no audit row (a grade
    is the local judge's derived output, as the extraction ledger is).
    """
    return PrepGradingSweep(
        unit_of_work=_extraction_unit_of_work(engine),
        model=local_model(settings),
        judge_model=settings.local_model_judge_model,
        budget=PrepGradingBudget(
            max_calls=settings.prep_grading_max_calls,
            daytime_max_calls=settings.prep_grading_daytime_max_calls,
            max_seconds=float(settings.prep_grading_max_seconds),
            window=parse_daily_window(settings.prep_extraction_window),
            zone=ZoneInfo(settings.prep_extraction_timezone),
            deadline=timedelta(hours=settings.prep_review_deadline_hours),
            max_attempts=settings.prep_grading_max_attempts,
        ),
        clock=utc_now,
    )


def prep_lesson_policy(settings: Settings) -> LessonPolicy:
    """PREPLOOP WP5/WP6: TTL, cap and auto-revert thresholds, from validated settings."""
    return lesson_policy(
        ttl_days=settings.prep_lesson_ttl_days,
        cap=settings.prep_lesson_cap_per_scope,
        revert=RevertThresholds(
            min_runs=settings.prep_lesson_revert_min_runs,
            metric_drop=settings.prep_lesson_revert_metric_drop,
            useful_drop=settings.prep_lesson_revert_useful_drop,
        ),
        deadline_hours=settings.prep_review_deadline_hours,
        embed_model=settings.local_model_embed_model,
    )


def prep_lessons_sweep(settings: Settings, engine: Engine) -> PrepLessonsSweep:
    """PREPLOOP WP5: the `prep_lessons` pass over `engine`, under its own embed slice.

    It shares the off-hours window and zone of `prep_extraction`. Gap searches,
    lessons and lesson events are derived state; each transaction writes no
    audit row (the extraction ledger's precedent). The index is read through
    the read-only `index_reader`.
    """
    return PrepLessonsSweep(
        unit_of_work=_extraction_unit_of_work(engine),
        model=local_model(settings),
        index=index_reader(engine),
        policy=prep_lesson_policy(settings),
        budget=PrepLessonsBudget(
            max_embeds=settings.prep_lessons_max_embeds,
            daytime_max_embeds=settings.prep_lessons_daytime_max_embeds,
            max_seconds=float(settings.prep_lessons_max_seconds),
            window=parse_daily_window(settings.prep_extraction_window),
            zone=ZoneInfo(settings.prep_extraction_timezone),
        ),
        clock=utc_now,
    )

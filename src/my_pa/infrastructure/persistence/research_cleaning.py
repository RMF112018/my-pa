"""MPI-DDEP 08: the rows that a research request leaves, and what is erased of them in time.

`application.research_cleaning` has the rule. The rows of `research_exchanges` stay without their
bytes: they say that something was asked once, and the wakes of the hour hang on them.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from datetime import datetime
from functools import partial
from typing import Any

from sqlalchemy import ColumnElement, Engine, Select, Text, cast, func, literal, select, tuple_
from sqlalchemy.dialects.postgresql import JSONB

from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    partition_criterion,
    principal_scoped,
)
from my_pa.infrastructure.persistence.tables import (
    meetings,
    prep_research_earlier,
    prep_research_returns,
    prep_worker_runs,
    prep_write_orders,
    research_exchanges,
)

__all__ = ["SqlResearchCleaning"]

_asked, _runs, _returns = research_exchanges, prep_worker_runs, prep_research_returns
_orders, _earlier = prep_write_orders, prep_research_earlier
#: Only the exchange closes a request. One that it left open is over when its synthesis is due.
_ended = func.coalesce(_asked.c.closed_at, _asked.c.synthesis_due)


class SqlResearchCleaning:
    """`CleaningRows`."""

    def __init__(self, engine: Engine, principal_id: str) -> None:
        self._engine, self._context = engine, capture_context(principal_id)
        self._mine = principal_id

    def ends(self, request_ids: Collection[str]) -> Mapping[str, datetime]:
        with self._engine.connect() as link:
            rows = link.execute(
                principal_scoped(
                    select(_asked.c.request_id, _ended.label("ended")), _asked, self._context
                ).where(_asked.c.request_id.in_(request_ids))
            ).all()
        return {row.request_id: row.ended for row in rows}

    def parts(
        self, texts_before: datetime, rest_before: datetime, now: datetime
    ) -> Mapping[str, Callable[[], int]]:
        """Each in a transaction of its own: what this login may not do keeps nothing else."""
        return {
            "returns": partial(self._forget_returns, texts_before),
            "copies": partial(self._forget_copies, texts_before),
            "reasons": partial(self._forget_reasons, texts_before),
            "earlier": partial(self._forget_earlier, texts_before, now),
            "requests": partial(self._forget_requests, rest_before),
            "runs": partial(self._forget_runs, rest_before),
            "records": partial(self._forget_records, rest_before),
        }

    def _over(self, before: datetime) -> Select[Any]:
        return principal_scoped(
            select(_asked.c.job_id, _asked.c.job_attempt), _asked, self._context
        ).where(_ended <= before, _asked.c.job_id.is_not(None))

    def _count(self, change: Any) -> int:  # noqa: ANN401 - an update or a delete with `returning`
        with self._engine.begin() as link:
            return len(link.execute(change).all())

    def _forget_returns(self, before: datetime) -> int:
        return self._count(
            _returns.delete()
            .where(
                partition_criterion(_returns, self._context),
                tuple_(_returns.c.job_id, _returns.c.attempt).in_(self._over(before)),
            )
            .returning(_returns.c.job_id)
        )

    def _forget_copies(self, before: datetime) -> int:
        """The reports beside a prep. The prep itself stands in its own table."""
        return self._count(
            _orders.update()
            .where(
                partition_criterion(_orders, self._context),
                tuple_(_orders.c.job_id, _orders.c.attempt).in_(self._over(before)),
                _orders.c.body["basis"].astext.is_not(None),
            )
            .values(body=_without(_orders.c.body, "basis"))
            .returning(_orders.c.job_id)
        )

    def _forget_reasons(self, before: datetime) -> int:
        """Of why a run ended only the closed words stay: behind them stand ids that a client
        chose, and it may have made one of a source's words."""
        one = func.jsonb_array_elements_text(_runs.c.body["reasons"]).column_valued("one")
        words = select(func.jsonb_agg(func.split_part(one, ":", 1))).scalar_subquery()
        return self._count(
            _runs.update()
            .where(
                partition_criterion(_runs, self._context),
                tuple_(_runs.c.job_id, _runs.c.attempt).in_(self._over(before)),
                _runs.c.body["reasons"].astext.contains(":"),
            )
            .values(body=_runs.c.body.op("||")(func.jsonb_build_object("reasons", words)))
            .returning(_runs.c.run_id)
        )

    def _forget_earlier(self, before: datetime, now: datetime) -> int:
        """What an update is compared with, once no update can come any more."""
        begun = principal_scoped(select(meetings.c.meeting_id), meetings, self._context).where(
            meetings.c.start_at <= now
        )
        return self._count(
            _earlier.delete()
            .where(
                partition_criterion(_earlier, self._context),
                _earlier.c.kept_at <= before,
                _earlier.c.meeting_id.in_(begun),
            )
            .returning(_earlier.c.meeting_id)
        )

    def _forget_requests(self, before: datetime) -> int:
        return self._count(
            _asked.update()
            .where(
                partition_criterion(_asked, self._context),
                _ended <= before,
                _asked.c.body != b"",
            )
            .values(body=b"")
            .returning(_asked.c.request_id)
        )

    def _forget_runs(self, before: datetime) -> int:
        """Also of a run that was left open: its claim is long gone, and its next turn ends it."""
        return self._count(
            _runs.update()
            .where(
                partition_criterion(_runs, self._context),
                _runs.c.updated_at <= before,
                _runs.c.body["request"].astext.is_not(None),
            )
            .values(body=_without(_runs.c.body, "request"))
            .returning(_runs.c.run_id)
        )

    def _forget_records(self, before: datetime) -> int:
        """By the database's own function: this login may not write to the table that a prep is
        judged by."""
        with self._engine.begin() as link:
            forget = func.knowledge.forget_research_records(self._mine, before)
            return int(link.execute(select(forget)).scalar_one())


def _without(body: ColumnElement[Any], name: str) -> ColumnElement[Any]:
    """The same record with nothing at this place, which its reader takes for `None`."""
    return body.op("||")(cast(literal(f'{{"{name}": null}}', Text), JSONB))

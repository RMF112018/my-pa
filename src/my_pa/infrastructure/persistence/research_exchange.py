"""MPI-DDEP 08: the rows of the exchange with the researchers outside (`4d9b7e2c6a15`)."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Engine, Row, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from my_pa.domain.meeting.research_exchange import MEETINGS_ONLY, Asked, Role, Wake
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    partition_criterion,
    principal_bound_values,
    principal_scoped,
)
from my_pa.infrastructure.persistence.tables import (
    research_exchange_wakes,
    research_exchanges,
)

__all__ = ["SqlResearchExchange"]

_ROLES = frozenset(role.value for role in Role)
_asked, _wakes = research_exchanges, research_exchange_wakes


class SqlResearchExchange:
    """`ExchangeStore`. A request is never changed but for its end, a wake but for its failure."""

    def __init__(self, engine: Engine, principal_id: str) -> None:
        self._engine, self._context = engine, capture_context(principal_id)

    def add(self, asked: Asked) -> bool:
        values: dict[str, object] = {
            "request_id": asked.request_id,
            "pipeline": asked.pipeline,
            "roles": [role.value for role in asked.roles],
            "job_id": asked.job_id,
            "job_attempt": asked.job_attempt,
            "body": asked.body,
            "opened_at": asked.opened_at,
            "lanes_due": asked.lanes_due,
            "synthesis_due": asked.synthesis_due,
        }
        with self._engine.begin() as link:
            made = link.execute(
                pg_insert(_asked)
                .values(principal_bound_values(values, _asked, self._context))
                .on_conflict_do_nothing()
                .returning(_asked.c.request_id)
            )
            return made.first() is not None

    def open(self) -> Sequence[Asked]:
        with self._engine.connect() as link:
            rows = link.execute(
                principal_scoped(select(_asked), _asked, self._context)
                .where(_asked.c.closed_at.is_(None), _asked.c.pipeline == MEETINGS_ONLY)
                .order_by(_asked.c.lanes_due, _asked.c.request_id)
            ).all()
        return _asked_of(rows)

    def close(self, request_id: str, outcome: str, at: datetime) -> None:
        """The first end stands."""
        with self._engine.begin() as link:
            link.execute(
                _asked.update()
                .where(
                    partition_criterion(_asked, self._context),
                    _asked.c.request_id == request_id,
                    _asked.c.closed_at.is_(None),
                )
                .values(closed_at=at, outcome=outcome)
            )

    def handed_in(self, since: datetime) -> Sequence[Asked]:
        with self._engine.connect() as link:
            rows = link.execute(
                principal_scoped(select(_asked), _asked, self._context)
                .where(
                    _asked.c.closed_at > since,
                    _asked.c.outcome == "handed_in",
                    _asked.c.pipeline == MEETINGS_ONLY,
                )
                .order_by(_asked.c.closed_at, _asked.c.request_id)
            ).all()
        return _asked_of(rows)

    def ended(self, request_id: str) -> str | None:
        with self._engine.connect() as link:
            return link.execute(
                principal_scoped(select(_asked.c.outcome), _asked, self._context).where(
                    _asked.c.request_id == request_id, _asked.c.closed_at.is_not(None)
                )
            ).scalar_one_or_none()

    def seen(self, since: datetime) -> dict[str, object]:
        """For the operator: what is open, and since then how requests ended and why wakes did
        not go out. Counts and closed words."""
        with self._engine.connect() as link:
            ends = link.execute(
                principal_scoped(
                    select(_asked.c.pipeline, _asked.c.outcome, func.count().label("many")),
                    _asked, self._context,
                )
                .where(or_(_asked.c.closed_at.is_(None), _asked.c.closed_at > since))
                .group_by(_asked.c.pipeline, _asked.c.outcome)
            ).all()  # fmt: skip
            unsent = link.execute(
                principal_scoped(
                    select(_wakes.c.not_sent, func.count().label("many")), _wakes, self._context
                )
                .where(_wakes.c.not_sent.is_not(None), _wakes.c.laid_at > since)
                .group_by(_wakes.c.not_sent)
            ).all()
        ended: dict[str, int] = {}
        for row in ends:
            ended[f"{row.pipeline}:{row.outcome or 'open'}"] = row.many
        return {
            "requests": dict(sorted(ended.items())),
            "wakes_not_sent": {row.not_sent: row.many for row in unsent},
        }

    def wakes(self, since: datetime) -> Sequence[Wake]:
        still = principal_scoped(select(_asked.c.request_id), _asked, self._context).where(
            _asked.c.closed_at.is_(None)
        )
        with self._engine.connect() as link:
            rows = link.execute(
                principal_scoped(select(_wakes), _wakes, self._context)
                .where(or_(_wakes.c.laid_at > since, _wakes.c.request_id.in_(still)))
                .order_by(_wakes.c.laid_at, _wakes.c.nonce)
            ).all()
        return tuple(
            Wake(
                row.request_id,
                Role(row.role) if row.role in _ROLES else None,
                row.attempt,
                row.laid_at,
                row.not_sent is None,
            )
            for row in rows
        )

    def lay(self, nonce: str, wake: Wake) -> None:
        values: dict[str, object] = {
            "nonce": nonce,
            "request_id": wake.request_id,
            "role": None if wake.role is None else wake.role.value,  # refused by the table
            "attempt": wake.attempt,
            "laid_at": wake.at,
        }
        with self._engine.begin() as link:
            link.execute(
                _wakes.insert().values(principal_bound_values(values, _wakes, self._context))
            )

    def count_daily(self, code: str, roles: Sequence[Role | None], at: datetime) -> None:
        """The daily briefing woke `roles` (`None`: the task that makes the notebook).

        It keeps its own requests; here is only what the hour's limit has to know, as a request
        that has already ended, so that nobody plans it and it goes with the others.
        """
        soon = timedelta(minutes=1)
        name = f"daily-{at:%Y%m%dT%H%M%S}-{hashlib.sha256(code.encode()).hexdigest()[:12]}"
        asked: dict[str, object] = {
            "request_id": name, "pipeline": "SCI-EB", "body": b"",
            "roles": sorted(_ROLES - {Role.SYNTHESIS.value}),
            "opened_at": at, "lanes_due": at + soon, "synthesis_due": at + 2 * soon,
            "closed_at": at, "outcome": "counted",
        }  # fmt: skip
        with self._engine.begin() as link:
            added = link.execute(
                pg_insert(_asked)
                .values(principal_bound_values(asked, _asked, self._context))
                .on_conflict_do_nothing()
                .returning(_asked.c.request_id)
            )
            for role in roles if added.first() is not None else ():
                said = "BRIEFING" if role is None else role.value
                wake: dict[str, object] = {
                    "nonce": f"{name}-{said}", "request_id": name, "role": said, "attempt": 1,
                    "laid_at": at,
                }  # fmt: skip
                link.execute(
                    _wakes.insert().values(principal_bound_values(wake, _wakes, self._context))
                )

    def not_sent(self, nonce: str, reason: str) -> None:
        with self._engine.begin() as link:
            link.execute(
                _wakes.update()
                .where(partition_criterion(_wakes, self._context), _wakes.c.nonce == nonce)
                .values(not_sent=reason)
            )


def _asked_of(rows: Iterable[Row[Any]]) -> tuple[Asked, ...]:
    return tuple(
        Asked(
            row.request_id,
            row.pipeline,
            tuple(Role(name) for name in row.roles),
            bytes(row.body),
            row.opened_at,
            row.lanes_due,
            row.synthesis_due,
            row.job_id,
            row.job_attempt,
        )
        for row in rows
    )

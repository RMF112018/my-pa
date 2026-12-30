"""MPI-DDEP 07: the rows and locks of the dispatcher's prep write, and its commit lock.

`SqlPrepWriteRepository` works in the transaction of the write (`UnitOfWork.prep_writes`).

**`hold_register` is what makes the register's version certain.** It takes `SHARE` locks on
every table that the version is made of: the Constraints, their parties, the categories, and the
entities whose names the owners have. PostgreSQL then lets no transaction change a row of them,
by whatever way, until this one ends; and it waits first for each one that has changed a row and
not ended yet. The read that follows sees all of these. No writer has to know of this, and no
shipped table gets a trigger or a column. The wait has a limit; past it nothing is stored.
"""

from __future__ import annotations

import base64
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Final

from sqlalchemy import Connection, Engine, Select, func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from my_pa.domain.meeting.prep import PrepItemInput
from my_pa.domain.meeting.prep_dispatch import PrepJob
from my_pa.domain.meeting.prep_sources import RegisterReading
from my_pa.domain.meeting.prep_write import PrepWriteOrder, PrepWriteReceipt
from my_pa.infrastructure.persistence.prep_dispatch import Provenance, stored_job
from my_pa.infrastructure.persistence.prep_sources import read_for_meeting
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    partition_criterion,
    principal_bound_values,
    principal_scoped,
)
from my_pa.infrastructure.persistence.tables import (
    prep_commit_locks,
    prep_dispatch_jobs,
    prep_research_earlier,
    prep_write_orders,
    prep_write_receipts,
    research_records,
    research_role_members,
)

__all__ = ["SqlPrepCommitLock", "SqlPrepReceipts", "SqlPrepWriteRepository"]

_orders, _receipts, _locks = prep_write_orders, prep_write_receipts, prep_commit_locks
_earlier, _records, _members = prep_research_earlier, research_records, research_role_members
#: All that a register's version is made of. In one statement, always in this order.
_HOLD: Final = text(
    "LOCK TABLE knowledge.constraint_categories, knowledge.project_constraints,"
    " knowledge.project_constraint_parties, knowledge.entities IN SHARE MODE"
)
_RECEIPT: Final = tuple(PrepWriteReceipt.__dataclass_fields__)


class SqlPrepWriteRepository:
    def __init__(self, connection: Connection) -> None:
        self._link = connection

    def hold_register(self, wait_ms: int) -> None:
        self._link.execute(select(func.set_config("lock_timeout", f"{int(wait_ms)}ms", True)))
        self._link.execute(_HOLD)

    def register(
        self, principal_id: str, meeting_id: str, project_id: str | None
    ) -> RegisterReading:
        return read_for_meeting(self._link, capture_context(principal_id), meeting_id, project_id)

    def lock_job(self, principal_id: str, job_id: str) -> PrepJob | None:
        """The job as stored, which nobody else can change until this transaction ends."""
        jobs = prep_dispatch_jobs
        row = self._link.execute(
            principal_scoped(select(jobs.c.body), jobs, capture_context(principal_id))
            .where(jobs.c.job_id == job_id, jobs.c.provenance == Provenance.DISPATCH.value)
            .with_for_update()
        ).one_or_none()
        return None if row is None else stored_job(row.body)

    def now(self) -> datetime:
        at: datetime = self._link.execute(select(func.clock_timestamp())).scalar_one()
        return at

    def lay(self, principal_id: str, order: PrepWriteOrder) -> bool:
        """Store it, or say that another one is there for this attempt."""
        context = capture_context(principal_id)
        self._link.execute(
            pg_insert(_orders)
            .values(
                principal_bound_values(
                    {
                        "job_id": order.job_id,
                        "attempt": order.attempt,
                        "meeting_id": order.meeting_id,
                        "body_sha256": order.body_sha256,
                        "register_id": order.register_id,
                        "register_version": order.register_version,
                        "body": _plain(order),
                    },
                    _orders,
                    context,
                )
            )
            .on_conflict_do_nothing()
        )
        return self.order(principal_id, order.job_id, order.attempt) == order

    def order(self, principal_id: str, job_id: str, attempt: int) -> PrepWriteOrder | None:
        row = self._link.execute(
            principal_scoped(
                select(_orders.c.body, _orders.c.body_sha256),
                _orders,
                capture_context(principal_id),
            ).where(_orders.c.job_id == job_id, _orders.c.attempt == attempt)
        ).one_or_none()
        if row is None:
            return None
        order = _order(row.body)
        return order if order.body_sha256 == row.body_sha256 else None

    def receipt(self, principal_id: str, job_id: str, attempt: int) -> PrepWriteReceipt | None:
        return self._receipt(
            principal_id, _receipts.c.job_id == job_id, _receipts.c.attempt == attempt
        )

    def receipt_of(
        self, principal_id: str, meeting_id: str, version: int
    ) -> PrepWriteReceipt | None:
        """The one behind a stored prep version; `None`: it was not written by this way."""
        return self._receipt(
            principal_id,
            _receipts.c.meeting_id == meeting_id,
            _receipts.c.committed_version == version,
        )

    def _receipt(self, principal_id: str, *only: Any) -> PrepWriteReceipt | None:  # noqa: ANN401
        columns = [_receipts.c[name] for name in _RECEIPT]
        row = self._link.execute(
            principal_scoped(select(*columns), _receipts, capture_context(principal_id)).where(
                *only
            )
        ).one_or_none()
        return None if row is None else PrepWriteReceipt(*row)

    def insert_receipt(self, principal_id: str, receipt: PrepWriteReceipt) -> None:
        values = {name: getattr(receipt, name) for name in _RECEIPT}
        self._link.execute(
            _receipts.insert().values(
                principal_bound_values(values, _receipts, capture_context(principal_id))
            )
        )

    def reading(self, principal_id: str, request_id: str, sha256: str) -> bytes | None:
        """The last judgement of the request, if it is this one, by who still is a reader, and
        nobody took it back. A later one of any kind means that the reader has to look again."""
        records = self._counting(principal_id, request_id, _records.c.sha256, _records.c.body)
        last = self._link.execute(
            records.order_by(_records.c.record_no.desc()).limit(1)
        ).one_or_none()
        return None if last is None or last.sha256 != sha256 else bytes(last.body)

    def judged(self, principal_id: str, request_id: str, sha256s: Sequence[str]) -> bool:
        """Whether each is a judgement of the request by who still is a reader, not taken back."""
        records = self._counting(principal_id, request_id, _records.c.sha256)
        found = set(self._link.scalars(records.where(_records.c.sha256.in_(sha256s))))
        return found == set(sha256s)

    @staticmethod
    def _counting(principal_id: str, request_id: str, *columns: Any) -> Select[Any]:  # noqa: ANN401
        """The judgements of the request that count now."""
        context = capture_context(principal_id)
        withdrawn = principal_scoped(select(_records.c.name), _records, context).where(
            _records.c.kind == "withdrawal"
        )
        reader = (
            principal_scoped(select(_members.c.member), _members, context)
            .where(
                _members.c.member == _records.c.written_by,
                _members.c.part == "reader",
                _members.c.revoked_at.is_(None),
            )
            .exists()
        )
        return principal_scoped(select(*columns), _records, context).where(
            _records.c.kind == "judgement",
            _records.c.request_id == request_id,
            reader,
            _records.c.sha256.not_in(withdrawn),
        )

    def keep_basis(self, principal_id: str, meeting_id: str, basis: bytes) -> None:
        """The latest first prep of the Meeting: a moved one has a first prep again."""
        values: dict[str, object] = {"meeting_id": meeting_id, "body": basis}
        self._link.execute(
            pg_insert(_earlier)
            .values(principal_bound_values(values, _earlier, capture_context(principal_id)))
            .on_conflict_do_update(
                index_elements=[_earlier.c.principal_id, _earlier.c.meeting_id],
                set_={"body": basis, "kept_at": func.clock_timestamp()},
            )
        )


class SqlPrepReceipts:
    """The receipts for who only reads them."""

    def __init__(self, engine: Engine, principal_id: str) -> None:
        self._engine, self._principal = engine, principal_id

    def receipt_of(self, meeting_id: str, version: int) -> PrepWriteReceipt | None:
        with self._engine.connect() as link:
            rows = SqlPrepWriteRepository(link)
            return rows.receipt_of(self._principal, meeting_id, version)


def _plain(order: PrepWriteOrder) -> dict[str, object]:
    plain = {
        name: getattr(order, name)
        for name in PrepWriteOrder.__dataclass_fields__
        if name not in ("body", "items", "basis")
    }
    return {
        **plain,
        "judgements": list(order.judgements),
        "body": base64.b64encode(order.body).decode(),
        "basis": None if order.basis is None else base64.b64encode(order.basis).decode(),
        "items": [item.document() for item in order.items],
        "items_sha256": order.items_sha256,
    }


def _order(body: dict[str, Any]) -> PrepWriteOrder:
    fields = dict(body)
    wanted = fields.pop("items_sha256")
    order = PrepWriteOrder(
        **{
            **fields,
            "body": base64.b64decode(fields["body"]),
            "basis": None if fields["basis"] is None else base64.b64decode(fields["basis"]),
            "judgements": tuple(fields.get("judgements", ())),
            "items": tuple(PrepItemInput.build(item) for item in fields["items"]),
        }
    )
    if order.items_sha256 != wanted:
        raise ValueError("the items of an order are not the ones that were laid")
    return order


class SqlPrepCommitLock:
    """`CommitLock`: one row for a principal. It outlasts sessions and processes, has no expiry,
    and only its own holder frees it. A row that is left names the job whose write has to be
    settled before anybody writes again."""

    def __init__(self, engine: Engine, principal_id: str) -> None:
        self._engine = engine
        self._context = capture_context(principal_id)

    def acquire(self, holder: str) -> bool:
        values = principal_bound_values({"holder": holder}, _locks, self._context)
        with self._engine.begin() as link:
            taken = link.execute(
                pg_insert(_locks).values(values).on_conflict_do_nothing().returning(_locks.c.holder)
            )
            return taken.first() is not None

    def release(self, holder: str) -> None:
        with self._engine.begin() as link:
            link.execute(
                _locks.delete().where(
                    partition_criterion(_locks, self._context), _locks.c.holder == holder
                )
            )

    def holder(self) -> str | None:
        with self._engine.connect() as link:
            found: str | None = link.execute(
                principal_scoped(select(_locks.c.holder), _locks, self._context)
            ).scalar_one_or_none()
            return found

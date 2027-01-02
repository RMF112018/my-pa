"""MPI-DDEP 07: the rows of the prep worker, and the research side's stores in PostgreSQL.

`SqlResearchRecords` is `Authority`, and has the reader's evidence and the controller's requests
(`application.research_stores` reads these). It only reads `research_records`. Who wrote a record
is what the database stored (migration `f0b7d24c8e16`), and a record counts only while its writer
still is a member in that part. A withdrawal takes back a digest, for good: the same bytes stored
once more do not count again.

`role_faults` says why the login of this process must not be trusted to be a mere worker. The
composition asks it before anything of the research side is made.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from typing import Any, Final

from sqlalchemy import Connection, Engine, bindparam, func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from my_pa.application.real_research import APPROVAL
from my_pa.domain.meeting.prep_run import WorkerRun, WorkerStage
from my_pa.domain.meeting.research_record import Kept, Roster
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    partition_criterion,
    principal_bound_values,
    principal_scoped,
)
from my_pa.infrastructure.persistence.tables import (
    prep_research_attempts,
    prep_research_earlier,
    prep_research_returns,
    prep_worker_runs,
    research_records,
    research_role_members,
)

__all__ = [
    "SqlResearchBook",
    "SqlResearchRecords",
    "SqlResearchReturns",
    "SqlWorkerRuns",
    "lacks_rights",
    "part_faults",
    "role_faults",
    "role_faults_in",
    "store_record",
]

_runs, _records, _members = prep_worker_runs, research_records, research_role_members
_attempts, _returns, _earlier = (
    prep_research_attempts,
    prep_research_returns,
    prep_research_earlier,
)


class SqlWorkerRuns:
    def __init__(self, engine: Engine, principal_id: str) -> None:
        self._engine, self._context = engine, capture_context(principal_id)

    def open_run(self, worker: str) -> WorkerRun | None:
        with self._engine.connect() as link:
            row = link.execute(
                principal_scoped(select(_runs.c.body), _runs, self._context).where(
                    _runs.c.worker == worker, _runs.c.is_open
                )
            ).one_or_none()
        return None if row is None else _run(row.body)

    def of_job(self, job_id: str) -> Sequence[WorkerRun]:
        with self._engine.connect() as link:
            rows = link.execute(
                principal_scoped(select(_runs.c.body), _runs, self._context)
                .where(_runs.c.job_id == job_id)
                .order_by(_runs.c.attempt)
            ).all()
        return tuple(_run(row.body) for row in rows)

    def roster_receipts(self, job_id: str, attempt: int) -> frozenset[str]:
        """The digest that the worker's side itself stored when it claimed this attempt."""
        found = (run.roster_sha256 for run in self.of_job(job_id) if run.attempt == attempt)
        return frozenset(sha for sha in found if sha is not None)

    def begin(self, run: WorkerRun) -> bool:
        values = {"run_id": run.run_id, "worker": run.worker, **_columns(run)}
        with self._engine.begin() as link:
            made = link.execute(
                pg_insert(_runs)
                .values(principal_bound_values(values, _runs, self._context))
                .on_conflict_do_nothing()
                .returning(_runs.c.run_id)
            )
            return made.first() is not None

    def store(self, run: WorkerRun, expected_row_version: int) -> bool:
        with self._engine.begin() as link:
            made = link.execute(
                _runs.update()
                .where(
                    partition_criterion(_runs, self._context),
                    _runs.c.run_id == run.run_id,
                    _runs.c.row_version == expected_row_version,
                )
                .values(_columns(run))
                .returning(_runs.c.run_id)
            )
            return made.first() is not None


def _columns(run: WorkerRun) -> dict[str, object]:
    body = {name: getattr(run, name) for name in WorkerRun.__dataclass_fields__}
    body["started_at"], body["updated_at"] = run.started_at.isoformat(), run.updated_at.isoformat()
    body["stage"] = run.stage.value
    body["reasons"] = list(run.reasons)
    body["passed"] = [[stage, at.isoformat()] for stage, at in run.passed]
    return {
        "stage": run.stage.value,
        "is_open": run.is_open,
        "job_id": run.job_id,
        "attempt": run.attempt,
        "row_version": run.row_version,
        "updated_at": run.updated_at,
        "body": body,
    }


def _run(body: Mapping[str, Any]) -> WorkerRun:
    return WorkerRun(
        **{
            **body,
            "started_at": datetime.fromisoformat(body["started_at"]),
            "updated_at": datetime.fromisoformat(body["updated_at"]),
            "stage": WorkerStage(body["stage"]),
            "reasons": tuple(body["reasons"]),
            "passed": tuple((s, datetime.fromisoformat(at)) for s, at in body["passed"]),
        }
    )


class SqlResearchBook:
    """The rows of the book. An attempt is used by one insert: of two hand-overs one is refused."""

    def __init__(self, engine: Engine, principal_id: str) -> None:
        self._engine, self._context = engine, capture_context(principal_id)

    def used_attempts(self) -> Collection[str]:
        with self._engine.connect() as link:
            return frozenset(
                link.scalars(
                    principal_scoped(select(_attempts.c.attempt_id), _attempts, self._context)
                )
            )

    def use(self, attempt_ids: Collection[str]) -> bool:
        rows = [
            principal_bound_values({"attempt_id": one}, _attempts, self._context)
            for one in sorted(set(attempt_ids))
        ]
        if not rows:
            return True
        with self._engine.begin() as link:
            made = link.execute(
                pg_insert(_attempts)
                .values(rows)
                .on_conflict_do_nothing()
                .returning(_attempts.c.attempt_id)
            )
            return len(made.all()) == len(rows)

    def earlier(self, meeting_id: str) -> bytes | None:
        with self._engine.connect() as link:
            body = link.execute(
                principal_scoped(select(_earlier.c.body), _earlier, self._context).where(
                    _earlier.c.meeting_id == meeting_id
                )
            ).scalar_one_or_none()
        return None if body is None else bytes(body)


class SqlResearchReturns:
    """Where a researcher hands in. One return for an attempt, and none is changed."""

    def __init__(self, engine: Engine, principal_id: str) -> None:
        self._engine, self._context = engine, capture_context(principal_id)

    def hand_in(self, job_id: str, attempt: int, body: bytes) -> bool:
        values = {
            "job_id": job_id,
            "attempt": attempt,
            "body": body,
            "sha256": func.encode(func.sha256(body), "hex"),
        }
        with self._engine.begin() as link:
            made = link.execute(
                pg_insert(_returns)
                .values(principal_bound_values(values, _returns, self._context))
                .on_conflict_do_nothing()
                .returning(_returns.c.job_id)
            )
            return made.first() is not None

    def returned(self, job_id: str, attempt: int) -> tuple[str, bytes] | None:
        with self._engine.connect() as link:
            row = link.execute(
                principal_scoped(
                    select(_returns.c.sha256, _returns.c.body), _returns, self._context
                ).where(_returns.c.job_id == job_id, _returns.c.attempt == attempt)
            ).one_or_none()
        return None if row is None else (row.sha256, bytes(row.body))


class SqlResearchRecords:
    """Read only. The parts and their logins are read again for each answer."""

    def __init__(self, engine: Engine, principal_id: str) -> None:
        self._engine, self._context = engine, capture_context(principal_id)
        self._handed_in = SqlResearchReturns(engine, principal_id)

    # ---- Authority ---------------------------------------------------------------------

    def roster(self, request_id: str) -> Roster | None:
        with self._engine.connect() as link:
            rows = link.execute(
                principal_scoped(
                    select(_members.c.member, _members.c.part), _members, self._context
                ).where(_members.c.revoked_at.is_(None))
            ).all()
        parts = {
            part: frozenset(row.member for row in rows if row.part == part)
            for part in ("owner", "controller", "reader", "worker")
        }
        if len(parts["owner"]) != 1:
            return None
        (owner,) = parts["owner"]
        return Roster(owner, parts["controller"], parts["reader"], parts["worker"])

    def capture(self, sha256: str) -> Kept | None:
        return self._last("capture", _records.c.sha256 == sha256)

    def kept_reads(self, request_id: str) -> Sequence[Kept]:
        return self._all("capture", _records.c.request_id == request_id)

    def authorizations(self, request_id: str) -> Sequence[Kept]:
        return self._all("authorization", _records.c.request_id == request_id)

    def policy(self, policy_id: str, revision: int) -> Kept | None:
        return self._last("policy", _records.c.name == f"{policy_id}@{revision}")

    def approval(self, reference: str) -> Kept | None:
        return self._last("approval", _records.c.name == reference)

    def real_research(self) -> Kept | None:
        """The newest approval of real research, if it still counts. An older one is never an
        answer: who withdraws the newest has ended all (`application.real_research`)."""
        newest = principal_scoped(
            select(func.max(_records.c.record_no)), _records, self._context
        ).where(_records.c.kind == "approval", _records.c.name == APPROVAL)
        return self._last("approval", _records.c.record_no == newest.scalar_subquery())

    def judgements(self, request_id: str) -> Sequence[Kept]:
        return self._all("judgement", _records.c.request_id == request_id)

    # ---- the independent reader --------------------------------------------------------

    def evidence(self, request_id: str) -> Kept | None:
        return self._last("evidence", _records.c.request_id == request_id)

    # ---- the worker's queue ------------------------------------------------------------

    def request(self, job_id: str, attempt: int) -> bytes | None:
        kept = self._last("request", _records.c.name == f"{job_id}/{attempt}")
        return None if kept is None else kept.body

    def finished(self, request_id: str, job_id: str, attempt: int) -> bytes | None:
        given = self._handed_in.returned(job_id, attempt)
        if given is None:
            return None
        sha, body = given
        done = self._last(
            "finished", _records.c.request_id == request_id, _records.c.name == sha
        )  # fmt: skip
        return None if done is None else body

    def handed_in(self, job_id: str, attempt: int) -> bytes | None:
        given = self._handed_in.returned(job_id, attempt)
        return None if given is None else given[1]

    # ---- the rows ----------------------------------------------------------------------

    def _last(self, kind: str, *only: Any) -> Kept | None:  # noqa: ANN401
        found = self._all(kind, *only)
        return found[-1] if found else None

    def _all(self, kind: str, *only: Any) -> Sequence[Kept]:  # noqa: ANN401
        withdrawn = principal_scoped(select(_records.c.name), _records, self._context).where(
            _records.c.kind == "withdrawal"
        )
        member = _PART[kind]
        with self._engine.connect() as link:
            rows = link.execute(
                principal_scoped(
                    select(_records.c.body, _records.c.written_by, _records.c.written_at),
                    _records,
                    self._context,
                )
                .where(
                    _records.c.kind == kind,
                    *only,
                    select(_members.c.member)
                    .where(
                        partition_criterion(_members, self._context),
                        _members.c.member == _records.c.written_by,
                        _members.c.part == member,
                        _members.c.revoked_at.is_(None),
                    )
                    .exists(),
                    _records.c.sha256.not_in(withdrawn),
                )
                .order_by(_records.c.record_no)
            ).all()
        return tuple(Kept(bytes(row.body), row.written_by, row.written_at) for row in rows)


_PART: Final = {
    "approval": "owner",
    "request": "controller",
    "policy": "controller",
    "authorization": "controller",
    "evidence": "reader",
    "capture": "reader",
    "judgement": "reader",
    "finished": "reader",
}


def store_record(
    link: Connection, principal_id: str, kind: str, name: str, body: bytes,
    request_id: str | None = None,
) -> None:  # fmt: skip
    """For the logins of the owner, a controller and a reader. The three columns that the
    trigger sets are given as empty: whatever stood there would not count."""
    values: dict[str, object] = {"kind": kind, "name": name, "body": body, "request_id": request_id,
              "sha256": "", "written_by": "", "written_at": func.clock_timestamp()}  # fmt: skip
    link.execute(
        _records.insert().values(
            principal_bound_values(values, _records, capture_context(principal_id))
        )
    )


#: `mine`: every role whose rights this login has or can take. The rights are asked for each of
#: them, for the whole table and for any single column of it.
_ROLE: Final = text(
    """
    WITH mine AS (
      SELECT oid, rolsuper, rolcreaterole FROM pg_catalog.pg_roles
       WHERE pg_catalog.pg_has_role(session_user, oid, 'MEMBER')
    ), kept AS (
      SELECT c.oid, c.relowner, c.relname, n.nspowner, c.relnamespace
        FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
       WHERE n.nspname = 'knowledge' AND c.relname IN ('research_records', 'research_role_members')
    ), guards AS (
      -- What refuses a wrong record, sets its time, and takes the old ones away.
      SELECT p.proowner FROM pg_catalog.pg_proc p
        JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
       WHERE n.nspname = 'knowledge' AND (
         p.proname IN ('research_store_clock', 'forget_research_records')
         OR p.oid IN (SELECT t.tgfoid FROM pg_catalog.pg_trigger t JOIN kept ON kept.oid = t.tgrelid
           WHERE NOT t.tgisinternal))
    ), parts AS (
      SELECT r.oid, m.part FROM knowledge.research_role_members m
        JOIN pg_catalog.pg_roles r ON r.rolname = m.member
       WHERE m.revoked_at IS NULL AND m.principal_id = :principal_id
    )
    SELECT (SELECT bool_or(rolsuper) FROM mine) AS is_super,
      (SELECT bool_or(rolcreaterole) FROM mine) AS may_make_roles,
      session_user <> current_user AS is_another,
      EXISTS (SELECT 1 FROM kept JOIN mine ON mine.oid = kept.relowner) AS is_owner,
      EXISTS (SELECT 1 FROM kept JOIN mine ON mine.oid = kept.nspowner) AS has_the_schema,
      EXISTS (SELECT 1 FROM kept, mine WHERE
        pg_catalog.has_table_privilege(mine.oid, kept.oid,
          'INSERT, UPDATE, DELETE, TRUNCATE, TRIGGER')
        OR pg_catalog.has_any_column_privilege(mine.oid, kept.oid, 'INSERT, UPDATE')) AS may_write,
      EXISTS (SELECT 1 FROM kept, mine WHERE
        pg_catalog.has_table_privilege(mine.oid, kept.oid, 'UPDATE, DELETE, TRUNCATE, TRIGGER')
        OR pg_catalog.has_any_column_privilege(mine.oid, kept.oid, 'UPDATE')
        OR (kept.relname = 'research_role_members'
          AND pg_catalog.has_any_column_privilege(mine.oid, kept.oid, 'INSERT'))) AS may_change,
      EXISTS (SELECT 1 FROM guards JOIN mine ON mine.oid = guards.proowner) AS has_a_guard,
      EXISTS (SELECT 1 FROM kept, mine WHERE
        pg_catalog.has_schema_privilege(mine.oid, kept.relnamespace, 'CREATE')) AS may_create,
      EXISTS (SELECT 1 FROM parts a JOIN parts b ON a.part <> b.part
        WHERE pg_catalog.pg_has_role(a.oid, b.oid, 'MEMBER')) AS shared
    """
)


def role_faults(engine: Engine, principal_id: str) -> tuple[str, ...]:
    """Empty: this login is a worker, and could not write what it is judged by."""
    with engine.connect() as link:
        return role_faults_in(link, principal_id)


def part_faults(engine: Engine, principal_id: str, part: str) -> tuple[str, ...]:
    """Empty: this login has this part, and no right that would make the part meaningless."""
    context = capture_context(principal_id)
    with engine.connect() as link:
        row = link.execute(_ROLE, {"principal_id": principal_id}).one()
        mine = link.execute(
            principal_scoped(select(_members.c.part), _members, context).where(
                _members.c.member == func.session_user(), _members.c.revoked_at.is_(None)
            )
        ).scalar_one_or_none()
    found = {
        f"{part}_is_a_superuser": row.is_super,
        f"{part}_may_make_roles": row.may_make_roles,
        f"{part}_has_taken_another_role": row.is_another,
        f"{part}_owns_the_records": row.is_owner,
        f"{part}_owns_the_schema": row.has_the_schema,
        f"{part}_owns_a_guard_of_the_records": row.has_a_guard,
        f"{part}_may_create_in_the_schema": row.may_create,
        # Who can write who has which part can give itself another.
        f"{part}_may_change_the_parts_or_records": row.may_change,
        "one_part_has_the_role_of_another": row.shared,
        f"login_is_no_{part}": mine != part,
    }
    return tuple(name for name, wrong in found.items() if wrong)


def lacks_rights(engine: Engine, rights: Sequence[tuple[str, Sequence[str]]]) -> bool:
    """Whether this login may not do one of these things, each a right and its tables."""
    asked = select(func.has_table_privilege(bindparam("of"), bindparam("right")))
    with engine.connect() as link:
        return not all(
            link.scalar(asked, {"of": f"knowledge.{table}", "right": right})
            for right, tables in rights
            for table in tables
        )


def role_faults_in(link: Connection, principal_id: str) -> tuple[str, ...]:
    context = capture_context(principal_id)
    row = link.execute(_ROLE, {"principal_id": principal_id}).one()
    part = link.execute(
        principal_scoped(select(_members.c.part), _members, context).where(
            _members.c.member == func.session_user(), _members.c.revoked_at.is_(None)
        )
    ).scalar_one_or_none()
    others = set(
        link.scalars(
            principal_scoped(select(_members.c.part), _members, context).where(
                _members.c.revoked_at.is_(None)
            )
        )
    )
    found = {
        "login_is_a_superuser": row.is_super,
        "login_may_make_roles": row.may_make_roles,
        "login_has_taken_another_role": row.is_another,
        "login_owns_the_records": row.is_owner,
        # Who owns the schema can drop what is in it, whoever owns that.
        "login_owns_the_schema": row.has_the_schema,
        "login_owns_a_guard_of_the_records": row.has_a_guard,
        "login_may_create_in_the_schema": row.may_create,
        "login_may_write_the_records": row.may_write,
        "one_part_has_the_role_of_another": row.shared,
        "login_is_no_worker": part != "worker",
        "no_owner": "owner" not in others,
        "no_reader": "reader" not in others,
        "no_controller": "controller" not in others,
    }
    return tuple(name for name, wrong in found.items() if wrong)

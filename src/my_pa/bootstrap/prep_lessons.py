"""PREPLOOP WP5/WP6: the prep lessons operator CLI.

```text
PYTHONPATH=src python -m my_pa.bootstrap.prep_lessons backtest
PYTHONPATH=src python -m my_pa.bootstrap.prep_lessons run
```

An operator command, not a capability: no MCP client can reach it.

* `backtest` (`prep_backtest_v1`) replays every settled Meeting in time order
  with only the lessons derivable from what was known before it started, and
  prints precision and recall with and without them, globally and per series
  (counts and means only: no id but series ids, no text). It runs in a
  read-only transaction (every transaction on its engine is `SET TRANSACTION
  READ ONLY`), calls no model and never needs a switch.
* `run` is one `prep_lessons` pass now, under the step's lock (`lock_held`
  while the cycle step holds it); the model asleep leaves runs unsearched (a
  counted skip) and derivation still runs. It prints the pass's counts.

The Principal is the local operator (`local_principal`). Exit `0` done, `1`
refused, `2` usage. Any failure prints `{"refused": "run_failed"}` only: no
traceback and no database error text (a CHECK's DETAIL can quote a value).
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import Engine, event

from my_pa.application.prep_lessons import backtest
from my_pa.bootstrap.gateway import local_principal
from my_pa.bootstrap.local_model import prep_lesson_policy, prep_lessons_sweep
from my_pa.bootstrap.settings import Settings, load_settings
from my_pa.contracts.ports import AuditSink
from my_pa.domain.audit.events import AuditEvent
from my_pa.domain.common.time import utc_now
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.jobs.cycle_scheduler import PREP_LESSONS_LOCK_KEY, single_flight
from my_pa.infrastructure.persistence.unit_of_work import SqlAlchemyUnitOfWork

__all__ = ["main", "read_only", "run_backtest"]


class _BacktestWritesNothing(AuditSink):
    def record(self, event: AuditEvent) -> None:
        raise RuntimeError("the backtest writes nothing")


def read_only(engine: Engine) -> Engine:
    """Make every transaction on `engine` read-only (the backtest's guarantee)."""

    @event.listens_for(engine, "begin")
    def _begin(connection: Any) -> None:  # noqa: ANN401 - SQLAlchemy's event signature
        connection.exec_driver_sql("SET TRANSACTION READ ONLY")

    return engine


def run_backtest(settings: Settings, engine: Engine, principal_id: str) -> dict[str, object]:
    """One `prep_backtest_v1` replay over `engine` (made read-only first)."""
    read_only(engine)
    with SqlAlchemyUnitOfWork(engine, audit=_BacktestWritesNothing()) as uow:
        return backtest(uow, principal_id, now=utc_now(), policy=prep_lesson_policy(settings))


def _print(document: Mapping[str, object]) -> None:
    print(json.dumps(document, sort_keys=True, default=str), flush=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="prep_lessons", description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("backtest", help="time-ordered replay; precision/recall with lessons")
    commands.add_parser("run", help="one prep_lessons pass now")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    settings = load_settings()
    principal = local_principal().principal_id
    engine = create_database_engine(settings.parsed_database_url(), statement_timeout_ms=120_000)
    try:
        if args.command == "backtest":
            _print(run_backtest(settings, engine, principal))
            return 0
        with single_flight(engine, key=PREP_LESSONS_LOCK_KEY) as held:
            if not held:
                _print({"refused": "lock_held"})
                return 1
            report = prep_lessons_sweep(settings, engine).sweep(principal)
        _print({"counts": dict(sorted(report.counts.items()))})
        return 0
    except Exception:
        # Never a traceback: a driver error can quote a value. One closed code instead.
        _print({"refused": "run_failed"})
        return 1
    finally:
        engine.dispose()


if __name__ == "__main__":  # pragma: no cover - the command line
    raise SystemExit(main())

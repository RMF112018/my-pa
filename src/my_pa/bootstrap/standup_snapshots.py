"""WP-SUS-1: the standup snapshot composition and its operator CLI.

```text
PYTHONPATH=src python -m my_pa.bootstrap.standup_snapshots run
PYTHONPATH=src python -m my_pa.bootstrap.standup_snapshots lists
PYTHONPATH=src python -m my_pa.bootstrap.standup_snapshots diff LIST_NAME \\
    [--earlier SNAPSHOT_ID] [--later SNAPSHOT_ID]
```

An operator command, not a capability: no MCP client can reach it. The cycles
plane composes the same `StandupSnapshotIngest` (`apps/worker.py`).

* `run` is one ingest pass now, under the step's lock (`lock_held` while the
  cycle step holds it); it prints the pass's counts.
* `lists` prints each list's snapshots: id, as-of date, rows, rejected rows,
  warnings and whether it found its Meeting. No path, no title.
* `diff` prints the change between two snapshots of a list (default its newest
  two): counts and item-keyed changes, never cell text.

The Principal is the local operator (`local_principal`). Exit `0` done, `1`
refused, `2` usage. Any failure prints `{"refused": "run_failed"}` only: no
traceback and no database error text (a CHECK's DETAIL can quote a cell).
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from datetime import datetime
from typing import Final

from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from my_pa.application.standup_snapshots import (
    StandupIngestSettings,
    StandupSnapshotIngest,
    StandupStoreError,
    diff_payload,
    snapshot_diff,
)
from my_pa.bootstrap.communications_ingest import ingest_workspace_stores
from my_pa.bootstrap.gateway import local_principal
from my_pa.bootstrap.settings import Settings, load_settings
from my_pa.domain.common.time import utc_now
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.jobs.cycle_scheduler import advisory_lock_key, single_flight
from my_pa.infrastructure.persistence.standup_snapshots import SqlStandupSnapshotStore

__all__ = [
    "STANDUP_SNAPSHOTS_LOCK_KEY",
    "main",
    "standup_sessions",
    "standup_snapshot_ingest",
]

#: The session advisory-lock key the cycle step and `run` contend for.
STANDUP_SNAPSHOTS_LOCK_KEY: Final = advisory_lock_key(b"my-pa-standup-snapshots")


def standup_sessions(
    engine: Engine,
) -> Callable[[], AbstractContextManager[SqlStandupSnapshotStore]]:
    """One transaction per session over the snapshot tables."""

    @contextmanager
    def session() -> Iterator[SqlStandupSnapshotStore]:
        try:
            with engine.begin() as connection:
                yield SqlStandupSnapshotStore(connection)
        except SQLAlchemyError:
            # The driver's message can quote a cell (a CHECK's DETAIL): only a code leaves.
            raise StandupStoreError("write_failed") from None

    return session


def standup_snapshot_ingest(
    settings: Settings,
    engine: Engine,
    *,
    clock: Callable[[], datetime] = utc_now,
    eager: bool = False,
) -> StandupSnapshotIngest:
    """The ingest pass over the configured workspace's meeting folders."""
    return StandupSnapshotIngest(
        stores=ingest_workspace_stores(settings, engine, eager=eager),
        sessions=standup_sessions(engine),
        settings=StandupIngestSettings(
            workspace_id=settings.standup_snapshots_workspace_id,
            prefix=settings.standup_snapshots_prefix,
            lookback_days=settings.standup_snapshots_lookback_days,
            max_new=settings.standup_snapshots_max_new,
            settle_seconds=settings.standup_snapshots_settle_seconds,
        ),
        clock=clock,
    )


def _print(document: Mapping[str, object]) -> None:
    print(json.dumps(document, sort_keys=True, default=str), flush=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="standup_snapshots", description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="one ingest pass now")
    commands.add_parser("lists", help="every list's snapshots")
    diff = commands.add_parser("diff", help="the change between two snapshots of a list")
    diff.add_argument("list_name")
    diff.add_argument("--earlier", default=None)
    diff.add_argument("--later", default=None)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    settings = load_settings()
    principal = local_principal().principal_id
    engine = create_database_engine(settings.parsed_database_url(), statement_timeout_ms=30_000)
    try:
        return _command(args, settings, engine, principal)
    except Exception:
        # Never a traceback: a driver error can quote a cell. One closed code instead.
        _print({"refused": "run_failed"})
        return 1
    finally:
        engine.dispose()


def _command(args: argparse.Namespace, settings: Settings, engine: Engine, principal: str) -> int:
    sessions = standup_sessions(engine)
    if args.command == "run":
        with single_flight(engine, key=STANDUP_SNAPSHOTS_LOCK_KEY) as held:
            if not held:
                _print({"refused": "lock_held"})
                return 1
            report = standup_snapshot_ingest(settings, engine).run(principal)
        _print({"counts": dict(sorted(report.counts.items()))})
        return 0
    if args.command == "lists":
        with sessions() as store:
            for name in store.list_names(principal):
                for summary in store.snapshots(principal, name):
                    _print(
                        {
                            "list_name": name,
                            "snapshot_id": summary.snapshot_id,
                            "as_of_date": summary.as_of_date.isoformat(),
                            "rows": summary.row_count,
                            "rows_rejected": summary.rows_rejected,
                            "parse_warnings": summary.parse_warnings,
                            "meeting_linked": summary.meeting_id is not None,
                        }
                    )
        return 0
    answer = snapshot_diff(
        sessions,
        principal,
        args.list_name,
        earlier_id=args.earlier,
        later_id=args.later,
    )
    _print(diff_payload(answer))
    return 0 if answer.diff is not None else 1


if __name__ == "__main__":  # pragma: no cover - the command line
    raise SystemExit(main())

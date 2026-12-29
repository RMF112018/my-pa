"""WP-RMNT-1: the notebook reads composition and the operator CLI.

```text
PYTHONPATH=src python -m my_pa.bootstrap.meeting_notebook_reads pull MEETING_ID \\
    --remote-path "/TBR/TBR Standup/<name>" --expected-database NAME
PYTHONPATH=src python -m my_pa.bootstrap.meeting_notebook_reads status
```

An operator command, not a capability: no MCP client can reach it. The cycles
plane composes the same `NotebookReadsPull` (`apps/worker.py`).

* `pull` pulls one notebook now, ignoring the window, for a Meeting of the
  local operator: the path of a notebook not in the delivery ledger (the
  2026-12-04 pilot notebooks) can be named here. Every guard of the step still
  runs. It refuses `target_mismatch` unless `--expected-database` names the
  database of `MY_PA_DATABASE_URL`, `puller_unconfigured` without
  `MY_PA_MEETING_NOTEBOOKS_RMAPI_CONFIG`, and `lock_held` while the delivery
  step, the pull step or `notebooks deliver` holds the notebook lock (one rmapi
  process at a time on the shared credential file).
* `status` prints the non-stale reads waiting for a client (`pending`), one
  JSON line each: read id, Meeting id, version, ink pages, status. No title.

The Principal is the local operator (`local_principal`). Exit `0` done, `1`
refused or failed, `2` usage.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import Engine

from my_pa.application.meeting_notebook_reads import (
    NotebookReadSettings,
    NotebookReadsPull,
)
from my_pa.bootstrap.communications_ingest import ingest_unit_of_work, ingest_workspace_stores
from my_pa.bootstrap.gateway import local_principal, notebook_read_sessions
from my_pa.bootstrap.meeting_notebooks import MEETING_NOTEBOOKS_LOCK_KEY
from my_pa.bootstrap.settings import Settings, load_settings
from my_pa.domain.common.time import utc_now
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.jobs.cycle_scheduler import single_flight
from my_pa.infrastructure.meeting_notebooks.pages import PdfiumNotebookPages
from my_pa.infrastructure.meeting_notebooks.rmapi import RmapiDelivery

__all__ = ["main", "notebook_read_settings", "notebook_reads_pull"]

type Log = Callable[[Mapping[str, object]], None]


def notebook_read_settings(settings: Settings) -> NotebookReadSettings:
    return NotebookReadSettings(
        workspace_id=settings.meeting_notebooks_workspace_id,
        timezone=settings.cycle_scheduler_timezone,
        run_budget=timedelta(seconds=settings.notebook_reads_run_budget_s),
        days_root=settings.report_notebooks_days_root,
        meetings=settings.notebook_reads_enabled,
        reports=settings.report_notebook_reads_enabled,
    )


def notebook_reads_pull(
    settings: Settings,
    engine: Engine,
    *,
    log: Log,
    clock: Callable[[], datetime] = utc_now,
    eager: bool = False,
) -> NotebookReadsPull:
    """The step's service: the read store, ingestion transactions, the stores, rmapi, pdfium."""
    config = settings.meeting_notebooks_rmapi_config
    return NotebookReadsPull(
        sessions=notebook_read_sessions(engine),
        unit_of_work=ingest_unit_of_work(engine),
        stores=ingest_workspace_stores(settings, engine, eager=eager),
        pull=(
            RmapiDelivery(
                config_path=Path(config),
                timeout_seconds=float(settings.meeting_notebooks_rmapi_timeout_s),
            )
            if config
            else None
        ),
        renderer=PdfiumNotebookPages(),
        settings=notebook_read_settings(settings),
        clock=clock,
        log=log,
    )


def _print(document: Mapping[str, object]) -> None:
    print(json.dumps(document, sort_keys=True, default=str), flush=True)


def _log_to_stderr(fields: Mapping[str, object]) -> None:
    print(json.dumps(fields, sort_keys=True, default=str), file=sys.stderr, flush=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="meeting_notebook_reads", description=(__doc__ or "").split("\n")[0]
    )
    commands = parser.add_subparsers(dest="command", required=True)
    pull = commands.add_parser("pull", help="pull one notebook now")
    pull.add_argument("meeting_id")
    pull.add_argument("--remote-path", required=True)
    pull.add_argument("--expected-database", required=True)
    commands.add_parser("status", help="the pending reads")
    return parser


def _refuse(code: str) -> int:
    _print({"refused": code})
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    settings = load_settings()
    principal = local_principal().principal_id
    if args.command == "pull":
        if settings.parsed_database_url().database != args.expected_database:
            return _refuse("target_mismatch")
        if not settings.meeting_notebooks_rmapi_config:
            return _refuse("puller_unconfigured")
    engine = create_database_engine(settings.parsed_database_url(), statement_timeout_ms=30_000)
    try:
        if args.command == "pull":
            service = notebook_reads_pull(settings, engine, log=_log_to_stderr)
            with single_flight(engine, key=MEETING_NOTEBOOKS_LOCK_KEY) as held:
                if not held:
                    return _refuse("lock_held")
                outcome = service.pull_now(principal, args.meeting_id, args.remote_path)
            _print(
                {
                    "meeting_id": args.meeting_id,
                    "outcome": outcome.code,
                    "read_id": outcome.read_id,
                    "version": outcome.version,
                    "detail": outcome.detail,
                }
            )
            return (
                0 if outcome.code in ("pulled", "unchanged", "no_ink", "notebook_unopened") else 1
            )
        with notebook_read_sessions(engine)() as store:
            reads = store.pending(principal, limit=200, after_read_id=None)
        for read in reads:
            _print(
                {
                    "read_id": read.read_id,
                    "meeting_id": read.meeting_id,
                    "operating_date": read.operating_date,
                    "version": read.version,
                    "ink_pages": list(read.ink_pages),
                    "status": read.status.value,
                    "pulled_at": read.created_at.isoformat(),
                }
            )
        return 0
    finally:
        engine.dispose()


if __name__ == "__main__":  # pragma: no cover - the command line
    raise SystemExit(main())

"""WP-RMNT-2: the notebook writes composition and the operator CLI.

```text
PYTHONPATH=src python -m my_pa.bootstrap.meeting_notebook_writes append READ_ID \\
    --expected-database NAME
PYTHONPATH=src python -m my_pa.bootstrap.meeting_notebook_writes summary MEETING_ID \\
    --remote-path "/TBR/TBR Meetings/<name>" --expected-database NAME
PYTHONPATH=src python -m my_pa.bootstrap.meeting_notebook_writes unblock \\
    --remote-path "/TBR/TBR Meetings/<name>" --expected-database NAME
```

An operator command, not a capability: no MCP client can reach it. The cycles
plane composes the same `NotebookWriter` (`apps/worker.py`).

* `append` appends one `transcribed` read now; `summary` inserts the Meeting's
  own Plaud summary into the notebook at that path now (ignoring the window);
  every guard of the steps still runs. `unblock` clears a notebook's block
  after the operator checked it on the tablet (runbook).
* Each refuses `target_mismatch` unless `--expected-database` names the
  database of `MY_PA_DATABASE_URL`; `append` and `summary` refuse
  `writer_unconfigured` without `MY_PA_MEETING_NOTEBOOKS_RMAPI_CONFIG`,
  `fonts_missing` without the DejaVu fonts, and `lock_held` while another
  notebook step holds the notebook lock.

The Principal is the local operator (`local_principal`). Exit `0` done, `1`
refused or failed, `2` usage.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import Engine

from my_pa.application.meeting_notebook_writes import (
    NotebookWriter,
    NotebookWriteSettings,
)
from my_pa.bootstrap.communications_ingest import ingest_workspace_stores
from my_pa.bootstrap.gateway import local_principal, notebook_read_sessions
from my_pa.bootstrap.meeting_notebooks import (
    MEETING_NOTEBOOKS_LOCK_KEY,
    NotebookCompositionError,
)
from my_pa.bootstrap.settings import Settings, load_settings
from my_pa.domain.common.time import utc_now
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.jobs.cycle_scheduler import single_flight
from my_pa.infrastructure.meeting_notebooks.render import locate_fonts
from my_pa.infrastructure.meeting_notebooks.rmapi import RmapiDelivery
from my_pa.infrastructure.meeting_notebooks.typed_pages import TypedPages

__all__ = ["main", "notebook_write_settings", "notebook_writer"]

type Log = Callable[[Mapping[str, object]], None]

_DONE = frozenset(
    {"appended", "already_appended", "inserted", "replaced", "unchanged", "summary_external"}
)


def notebook_write_settings(settings: Settings) -> NotebookWriteSettings:
    return NotebookWriteSettings(
        timezone=settings.cycle_scheduler_timezone,
        archive_folder=settings.notebook_summary_archive_folder,
        run_budget=timedelta(seconds=settings.notebook_writes_run_budget_s),
        insert_reserve=timedelta(seconds=settings.meeting_notebooks_rmapi_timeout_s),
        quiet_period=timedelta(minutes=settings.notebook_summary_quiet_minutes),
    )


def notebook_writer(
    settings: Settings,
    engine: Engine,
    *,
    log: Log,
    clock: Callable[[], datetime] = utc_now,
    eager: bool = False,
) -> NotebookWriter:
    """Both write steps' service; `fonts_missing` when DejaVu cannot be found."""
    fonts = locate_fonts(settings.meeting_notebooks_font_dir or None)
    if fonts is None:
        raise NotebookCompositionError("fonts_missing")
    config = settings.meeting_notebooks_rmapi_config
    return NotebookWriter(
        sessions=notebook_read_sessions(engine),
        writer=(
            RmapiDelivery(
                config_path=Path(config),
                timeout_seconds=float(settings.meeting_notebooks_rmapi_timeout_s),
            )
            if config
            else None
        ),
        renderer=TypedPages(fonts),
        stores=ingest_workspace_stores(settings, engine, eager=eager),
        settings=notebook_write_settings(settings),
        clock=clock,
        log=log,
    )


def _print(document: Mapping[str, object]) -> None:
    print(json.dumps(document, sort_keys=True, default=str), flush=True)


def _log_to_stderr(fields: Mapping[str, object]) -> None:
    print(json.dumps(fields, sort_keys=True, default=str), file=sys.stderr, flush=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="meeting_notebook_writes", description=(__doc__ or "").split("\n")[0]
    )
    commands = parser.add_subparsers(dest="command", required=True)
    append = commands.add_parser("append", help="append one transcribed read now")
    append.add_argument("read_id")
    append.add_argument("--expected-database", required=True)
    summary = commands.add_parser("summary", help="insert one notebook's Plaud summary now")
    summary.add_argument("meeting_id")
    summary.add_argument("--remote-path", required=True)
    summary.add_argument("--expected-database", required=True)
    unblock = commands.add_parser("unblock", help="clear a notebook's write block")
    unblock.add_argument("--remote-path", required=True)
    unblock.add_argument("--expected-database", required=True)
    return parser


def unblock_notebook(engine: Engine, principal_id: str, remote_path: str) -> str:
    """Clear a notebook's write block (the operator checked it on the tablet).

    Under the notebook lock, so it never interleaves with a running write step.
    """
    with single_flight(engine, key=MEETING_NOTEBOOKS_LOCK_KEY) as held:
        if not held:
            return "lock_held"
        with notebook_read_sessions(engine)() as store:
            state = store.write_state(principal_id, remote_path)
            if state is None or (
                state.blocked_reason is None and state.summary_blocked_reason is None
            ):
                return "not_blocked"
            store.save_write_state(
                principal_id,
                replace(state, blocked_reason=None, summary_blocked_reason=None),
                utc_now(),
            )
    return "unblocked"


def _refuse(code: str) -> int:
    _print({"refused": code})
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    settings = load_settings()
    principal = local_principal().principal_id
    if settings.parsed_database_url().database != args.expected_database:
        return _refuse("target_mismatch")
    if args.command != "unblock" and not settings.meeting_notebooks_rmapi_config:
        return _refuse("writer_unconfigured")
    engine = create_database_engine(settings.parsed_database_url(), statement_timeout_ms=30_000)
    try:
        if args.command == "unblock":
            code = unblock_notebook(engine, principal, args.remote_path)
            _print({"remote_path": args.remote_path, "outcome": code})
            return 0 if code == "unblocked" else 1
        try:
            service = notebook_writer(settings, engine, log=_log_to_stderr)
        except NotebookCompositionError as error:
            return _refuse(error.code)
        with single_flight(engine, key=MEETING_NOTEBOOKS_LOCK_KEY) as held:
            if not held:
                return _refuse("lock_held")
            if args.command == "append":
                outcome = service.append_now(principal, args.read_id)
            else:
                outcome = service.summary_now(principal, args.meeting_id, args.remote_path)
        _print(
            {
                "outcome": outcome.code,
                "read_id": outcome.read_id,
                "remote_path": outcome.remote_path,
                "detail": outcome.detail,
            }
        )
        return 0 if outcome.code in _DONE else 1
    finally:
        engine.dispose()


if __name__ == "__main__":  # pragma: no cover - the command line
    raise SystemExit(main())

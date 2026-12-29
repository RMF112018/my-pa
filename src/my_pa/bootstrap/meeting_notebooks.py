"""WP-RMNB: the meeting notebook composition and the operator CLI.

```text
PYTHONPATH=src python -m my_pa.bootstrap.meeting_notebooks preview MEETING_ID --out FILE.pdf
PYTHONPATH=src python -m my_pa.bootstrap.meeting_notebooks deliver MEETING_ID \\
    --expected-database NAME
PYTHONPATH=src python -m my_pa.bootstrap.meeting_notebooks status [--date YYYY-MM-DD]
```

An operator command, not a capability: no MCP client can reach it. The cycles
plane composes the same `MeetingNotebookDelivery` (`apps/worker.py`), so the CLI
and the step build, check and deliver identically.

* `preview` builds the notebook a Meeting would get now and writes it to
  `--out` (a new file, created exclusively; never overwritten). Nothing else is written: no ledger
  row, no NAS copy, no upload. It prints one JSON line: name, kind, pages,
  bytes, SHA-256 and any failed check.
* `deliver` builds, checks, copies to the NAS and uploads now, ignoring the due
  window and the retry backoff (the skip rules and the same-bytes rule still
  hold). It refuses `target_mismatch` unless `--expected-database` names the
  database of `MY_PA_DATABASE_URL`, `uploader_unconfigured` without
  `MY_PA_MEETING_NOTEBOOKS_RMAPI_CONFIG`, and `lock_held` while the cycle step
  (or another `deliver`) holds the notebook lock, so a notebook is never
  uploaded by two processes at once.
* `status` lists the ledger rows of one local date (default today, in
  `MY_PA_CYCLE_SCHEDULER_TIMEZONE`): Meeting id, start, kind, prep version,
  status (`failed:check` style), attempts, pages and remote path. No title. For a
  standup whose notebook is kept although its prep, title or time has changed, or
  whose upload is in doubt, `held` says so (`standup_kept`, `standup_unresolved`).

The Principal is the local operator (`local_principal`). Exit `0` done, `1`
refused or failed, `2` usage.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Final
from zoneinfo import ZoneInfo

from sqlalchemy import Engine

from my_pa.application.meeting_notebook_delivery import (
    MeetingNotebookDelivery,
    NotebookSettings,
)
from my_pa.bootstrap.communications_ingest import ingest_unit_of_work, ingest_workspace_stores
from my_pa.bootstrap.gateway import local_principal
from my_pa.bootstrap.prep_ownership import ownership
from my_pa.bootstrap.settings import Settings, load_settings
from my_pa.domain.common.time import utc_now
from my_pa.domain.meeting.notebook_enriched import ContentHoldError
from my_pa.domain.meeting.prep_roster import Ownership
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.jobs.cycle_scheduler import advisory_lock_key, single_flight
from my_pa.infrastructure.meeting_notebooks.render import NotebookPdf, locate_fonts
from my_pa.infrastructure.meeting_notebooks.rmapi import RmapiDelivery

__all__ = [
    "MEETING_NOTEBOOKS_LOCK_KEY",
    "NotebookCompositionError",
    "main",
    "meeting_notebook_delivery",
    "notebook_pdf",
    "notebook_settings",
]

#: The session advisory-lock key the cycle step and `deliver` contend for.
MEETING_NOTEBOOKS_LOCK_KEY: Final = advisory_lock_key(b"my-pa-meeting-notebooks")
_STATUS_LIMIT: Final = 200

type Log = Callable[[Mapping[str, object]], None]


class NotebookCompositionError(Exception):
    """The step cannot be composed; `code` is closed (`fonts_missing`)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def notebook_pdf(settings: Settings) -> NotebookPdf:
    """The renderer over the DejaVu fonts, or `fonts_missing`."""
    fonts = locate_fonts(settings.meeting_notebooks_font_dir or None)
    if fonts is None:
        raise NotebookCompositionError("fonts_missing")
    return NotebookPdf(fonts)


def notebook_settings(
    settings: Settings, owned: Callable[[], Ownership] = Ownership
) -> NotebookSettings:
    """`owned`: what the immutable step has (`prep_ownership.ownership`)."""
    return NotebookSettings(
        lead=timedelta(minutes=settings.meeting_notebooks_lead_minutes),
        remote_folder=settings.meeting_notebooks_remote_folder,
        workspace_id=settings.meeting_notebooks_workspace_id,
        tick_budget=timedelta(seconds=settings.meeting_notebooks_tick_budget_s),
        replace_cutoff=timedelta(minutes=settings.meeting_notebooks_replace_cutoff_minutes),
        keep_series_id=(
            settings.meeting_notebooks_standup_series_id
            if settings.meeting_notebooks_keep_standup
            else ""
        ),
        edition_owner=owned,
    )


def meeting_notebook_delivery(
    settings: Settings,
    engine: Engine,
    *,
    log: Log,
    clock: Callable[[], datetime] = utc_now,
    eager: bool = False,
) -> MeetingNotebookDelivery:
    """The step's service: ingestion transactions (no audit), the stores, the renderer, rmapi."""
    config = settings.meeting_notebooks_rmapi_config
    return MeetingNotebookDelivery(
        unit_of_work=ingest_unit_of_work(engine),
        stores=ingest_workspace_stores(settings, engine, eager=eager),
        pdf=notebook_pdf(settings),
        delivery=(
            RmapiDelivery(
                config_path=Path(config),
                timeout_seconds=float(settings.meeting_notebooks_rmapi_timeout_s),
            )
            if config
            else None
        ),
        settings=notebook_settings(
            settings,
            lambda: ownership(settings, engine, local_principal().principal_id, clock()),
        ),
        clock=clock,
        log=log,
    )


# --- the CLI -------------------------------------------------------------------------


def _print(document: Mapping[str, object]) -> None:
    print(json.dumps(document, sort_keys=True, default=str), flush=True)


def _log_to_stderr(fields: Mapping[str, object]) -> None:
    """The CLI prints its own one line; the service's log lines go to standard error."""
    print(json.dumps(fields, sort_keys=True, default=str), file=sys.stderr, flush=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="meeting_notebooks", description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    preview = commands.add_parser("preview", help="build to a local file; upload nothing")
    preview.add_argument("meeting_id")
    preview.add_argument("--out", required=True, type=Path)
    deliver = commands.add_parser("deliver", help="build, copy to the NAS and upload now")
    deliver.add_argument("meeting_id")
    deliver.add_argument("--expected-database", required=True)
    deliver.add_argument(
        "--recheck",
        action="store_true",
        help="ask the cloud again even when the inputs are unchanged (every guard still runs)",
    )
    status = commands.add_parser("status", help="the ledger rows of one local date")
    status.add_argument("--date", type=date.fromisoformat, default=None)
    return parser


def _refuse(code: str) -> int:
    _print({"refused": code})
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    settings = load_settings()
    principal = local_principal().principal_id
    if args.command == "preview" and (args.out.exists() or not args.out.parent.is_dir()):
        return _refuse("out_unwritable")
    if args.command == "deliver":
        if settings.parsed_database_url().database != args.expected_database:
            return _refuse("target_mismatch")
        if not settings.meeting_notebooks_rmapi_config:
            return _refuse("uploader_unconfigured")
    engine = create_database_engine(settings.parsed_database_url(), statement_timeout_ms=30_000)
    try:
        try:
            service = meeting_notebook_delivery(settings, engine, log=_log_to_stderr)
        except NotebookCompositionError as error:
            return _refuse(error.code)
        if args.command == "preview":
            try:
                built = service.preview(principal, args.meeting_id)
            except ContentHoldError as refused:
                return _refuse(f"layout_{refused.code}")
            if built is None:
                return _refuse("not_found")
            with args.out.open("xb") as out:
                out.write(built.pdf)
            _print(
                {
                    "name": built.layout.name,
                    "kind": built.kind.value,
                    "pages": built.page_count,
                    "bytes": len(built.pdf),
                    "sha256": built.sha256,
                    "failed_checks": list(built.failures),
                    "warnings": list(built.layout.warnings),
                    "fallback": built.fallback,
                }
            )
            return 0
        if args.command == "deliver":
            with single_flight(engine, key=MEETING_NOTEBOOKS_LOCK_KEY) as held:
                if not held:
                    return _refuse("lock_held")
                outcome = service.deliver_now(principal, args.meeting_id, recheck=args.recheck)
            _print(
                {
                    "meeting_id": outcome.meeting_id,
                    "outcome": outcome.code,
                    "kind": None if outcome.kind is None else outcome.kind.value,
                    "reason": outcome.reason,
                    "detail": outcome.detail,
                }
            )
            return 0 if outcome.code in ("delivered", "unchanged") else 1
        zone = ZoneInfo(settings.cycle_scheduler_timezone)
        day = args.date or utc_now().astimezone(zone).date()
        since = datetime.combine(day, time(0), tzinfo=zone)
        with ingest_unit_of_work(engine)() as unit:
            entries = unit.meeting_notebooks.list_deliveries(
                principal,
                since=since,
                until=since + timedelta(days=1),
                limit=_STATUS_LIMIT,
            )
        for entry in entries:
            record = entry.record
            kept = service.held(principal, record.meeting_id)
            status = record.status.value
            if record.reason_code:
                status = f"{status}:{record.reason_code}"
            _print(
                {
                    "meeting_id": record.meeting_id,
                    "start_at": entry.start_at.astimezone(zone).isoformat(),
                    "kind": record.kind.value,
                    "prep_version": record.prep_version_number,
                    "status": status,
                    "attempts": record.attempts,
                    "pages": record.page_count,
                    "remote_path": record.remote_path,
                    "updated_at": record.updated_at.isoformat(),
                    **({} if kept is None else {"held": kept}),
                }
            )
        return 0
    finally:
        engine.dispose()


if __name__ == "__main__":  # pragma: no cover - the command line
    raise SystemExit(main())

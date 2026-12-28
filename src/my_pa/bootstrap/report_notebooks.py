"""The daily report notebook's composition and operator CLI (delivery contract R06).

```text
PYTHONPATH=src python -m my_pa.bootstrap.report_notebooks preview YYYY-MM-DD --out FILE.pdf
PYTHONPATH=src python -m my_pa.bootstrap.report_notebooks status
```

An operator command, not a capability. `preview` admits and draws a day's notebook exactly
as the cycles plane would and writes it to a new local file: no ledger row, no workspace
file, no cloud call. `status` lists the newest days of the ledger, and says when a delivered
day's report has a newer version than its notebook (the notebook is never changed for it).
There is no command that sends one: only the step does, on the day itself.

Exit `0` done, `1` refused, `2` usage.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Final

from sqlalchemy import Engine

from my_pa.application.report_notebook_delivery import (
    ReportNotebookDelivery,
    ReportNotebookSettings,
)
from my_pa.bootstrap.communications_ingest import ingest_unit_of_work, ingest_workspace_stores
from my_pa.bootstrap.gateway import local_principal, report_content_store
from my_pa.bootstrap.meeting_notebooks import NotebookCompositionError, notebook_pdf
from my_pa.bootstrap.settings import Settings, load_settings
from my_pa.domain.common.time import utc_now
from my_pa.domain.meeting.notebook_enriched import ContentHoldError
from my_pa.domain.reports.daily_brief import DailyBriefHold
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.meeting_notebooks.rmapi import RmapiDelivery

__all__ = ["main", "report_notebook_delivery"]

_STATUS_LIMIT: Final = 30

type Log = Callable[[Mapping[str, object]], None]


def report_notebook_delivery(
    settings: Settings,
    engine: Engine,
    *,
    log: Log,
    clock: Callable[[], datetime] = utc_now,
    eager: bool = False,
) -> ReportNotebookDelivery:
    config = settings.meeting_notebooks_rmapi_config
    return ReportNotebookDelivery(
        unit_of_work=ingest_unit_of_work(engine),
        stores=ingest_workspace_stores(settings, engine, eager=eager),
        content_store=report_content_store(settings, engine),
        pdf=notebook_pdf(settings),
        delivery=(
            RmapiDelivery(
                config_path=Path(config),
                timeout_seconds=float(settings.meeting_notebooks_rmapi_timeout_s),
            )
            if config
            else None
        ),
        settings=ReportNotebookSettings(
            workspace_id=settings.meeting_notebooks_workspace_id,
            days_root=settings.report_notebooks_days_root,
            remote_folder=settings.report_notebooks_remote_folder,
            remote_folder_id=settings.report_notebooks_remote_folder_id,
            first_day=settings.report_notebooks_first_day,
            tick_budget=timedelta(seconds=settings.meeting_notebooks_tick_budget_s),
        ),
        clock=clock,
        log=log,
    )


def _print(document: Mapping[str, object]) -> None:
    print(json.dumps(document, sort_keys=True, default=str), flush=True)


def _log_to_stderr(fields: Mapping[str, object]) -> None:
    print(json.dumps(fields, sort_keys=True, default=str), file=sys.stderr, flush=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="report_notebooks", description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    preview = commands.add_parser("preview", help="draw to a new local file; send nothing")
    preview.add_argument("day", type=date.fromisoformat)
    preview.add_argument("--out", required=True, type=Path)
    commands.add_parser("status", help="the newest days of the ledger")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "preview" and (args.out.exists() or not args.out.parent.is_dir()):
        _print({"refused": "out_unwritable"})
        return 1
    settings = load_settings()
    principal = local_principal().principal_id
    engine = create_database_engine(settings.parsed_database_url(), statement_timeout_ms=30_000)
    try:
        if args.command == "preview":
            try:
                service = report_notebook_delivery(settings, engine, log=_log_to_stderr)
                built = service.build(principal, args.day)
            except (NotebookCompositionError, DailyBriefHold, ContentHoldError) as refused:
                _print({"refused": refused.code})
                return 1
            with args.out.open("xb") as out:
                out.write(built.pdf)
            _print(
                {
                    "name": built.layout.name,
                    "pages": len(built.layout.pages),
                    "bytes": len(built.pdf),
                    "sha256": built.sha256,
                    "layout_sha256": built.layout_sha256,
                    "report_version_id": built.admitted.report.version_id,
                    "late": built.admitted.late,
                    "sections": dict(built.layout.section_pages),
                }
            )
            return 0
        with ingest_unit_of_work(engine)() as unit:
            for record in unit.report_notebooks.recent(principal, limit=_STATUS_LIMIT):
                bound = record.binding
                stored = None
                if bound is not None:
                    stored = unit.general_reports.read_version(
                        bound.report_id, principal_id=principal, version_id=bound.version_id
                    )
                _print(
                    {
                        "day": record.operating_date.isoformat(),
                        "status": record.status.value,
                        "reason": record.reason_code,
                        "attempts": record.attempts,
                        "pages": None if bound is None else bound.page_count,
                        "report_version": None if bound is None else bound.version_number,
                        "report_has_newer_version": bound is not None
                        and stored is not None
                        and stored.root.head_version_id != bound.version_id,
                        "updated_at": record.updated_at.isoformat(),
                    }
                )
        return 0
    finally:
        engine.dispose()


if __name__ == "__main__":  # pragma: no cover - the command line
    raise SystemExit(main())

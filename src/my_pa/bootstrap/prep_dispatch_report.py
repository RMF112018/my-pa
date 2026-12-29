"""MPI-DDEP D2: the report-only prep dispatch composition and its operator CLI.

```text
PYTHONPATH=src python -m my_pa.bootstrap.prep_dispatch_report
```

An operator command, not a capability: no MCP client can reach it. It makes one report
now, under the lock of the `cycles` step that composes the same service, and prints it as
one JSON document: Meeting and job ids, times and counts; never a title, a person or
prep text. Every time under `forecasts` is hypothetical (`application.prep_dispatch_report`).

It reads `meetings` and `meeting_series` in read-only transactions and writes
`prep_dispatch_jobs`. It composes no commit lock, native prep or wake.

Exit `0` a report that adds up, `3` a report with `faults`, `1` refused. A failure
prints `{"refused": code}` only: no traceback and no database error text.
"""

from __future__ import annotations

import argparse
import json
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Final

from sqlalchemy import Engine

from my_pa.application.prep_dispatch_report import LedgerInUseError, PrepDispatchReport, Report
from my_pa.bootstrap.gateway import local_principal
from my_pa.bootstrap.settings import Settings, SettingsError, load_settings
from my_pa.domain.common.time import utc_now
from my_pa.domain.meeting.prep_roster import Disposition
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.jobs.cycle_scheduler import advisory_lock_key, single_flight
from my_pa.infrastructure.persistence.prep_dispatch import (
    Provenance,
    SqlPrepJobLedger,
    SqlPrepRoster,
)

__all__ = [
    "PREP_DISPATCH_REPORT_LOCK_KEY",
    "main",
    "prep_dispatch_report",
    "report_counts",
    "report_document",
]

#: The session advisory-lock key of this step and command. Not the production prep lock.
PREP_DISPATCH_REPORT_LOCK_KEY: Final = advisory_lock_key(b"my-pa-prep-dispatch-report")


def prep_dispatch_report(
    settings: Settings,
    engine: Engine,
    principal_id: str,
    *,
    clock: Callable[[], datetime] = utc_now,
) -> PrepDispatchReport:
    return PrepDispatchReport(
        dispatched=SqlPrepJobLedger(engine, principal_id, Provenance.DISPATCH).is_used,
        source=SqlPrepRoster(engine, principal_id),
        ledger=SqlPrepJobLedger(engine, principal_id, Provenance.REPORT_ONLY),
        clock=clock,
        timer=time.perf_counter,
        rules=settings.prep_dispatch_excluded(),
    )


def report_counts(report: Report) -> dict[str, object]:
    """Counts only, for the log line."""
    roster = report.roster
    return {
        "faults": list(report.faults),
        "counts": {
            "rows": 0 if roster is None else roster.rows,
            "eligible": 0 if roster is None else roster.by_disposition.get(Disposition.ELIGIBLE, 0),
            "forecasts": len(report.forecasts),
            "held": len(report.held),
            "exclusions_unmatched": report.exclusions_unmatched,
            "exclusions_ambiguous": report.exclusions_ambiguous,
            "begun": report.begun,
            "interrupted": report.interrupted,
            "elapsed": report.elapsed_jobs,
            **{outlook.value: count for outlook, count in report.outlooks.items()},
        },
    }


def _iso(at: datetime | None) -> str | None:
    return None if at is None else at.isoformat()


def _minutes(span: timedelta | None) -> float | None:
    return None if span is None else span.total_seconds() / 60


def report_document(report: Report) -> dict[str, object]:
    roster = report.roster
    return {
        "mode": "report_only",
        "at": report.at.isoformat(),
        "faults": list(report.faults),
        "roster": None
        if roster is None
        else {
            "window_from": roster.window_from.isoformat(),
            "window_until": roster.window_until.isoformat(),
            # The same bounds on the owner's clock: the first and last day are not whole.
            "local_from": roster.window_from.astimezone(report.zone).isoformat(),
            "local_until": roster.window_until.astimezone(report.zone).isoformat(),
            "rows": roster.rows,
            "rows_per_page": list(roster.rows_per_page),
            "terminal": roster.terminal,
            "last_meeting_id": roster.last_meeting_id,
            "unique": roster.unique,
            "repeated": dict(roster.repeated),
            "by_status": dict(sorted(roster.by_status.items())),
            "by_disposition": {
                key.value: count for key, count in sorted(roster.by_disposition.items())
            },
            "digest": roster.digest,
        },
        "calendar": None
        if report.calendar is None
        else [[meeting_id, note.value] for meeting_id, note in report.calendar],
        "outlooks": {outlook.value: count for outlook, count in report.outlooks.items()},
        "forecasts": [
            {
                "job_id": f.job_id,
                "meeting_id": f.meeting_id,
                "phase": f.phase.value,
                "schedule_revision": f.schedule_revision,
                "source_version": f.source_version,
                "start_at": f.start_at.isoformat(),
                "native_deadline": f.native_deadline.isoformat(),
                "device_deadline": f.device_deadline.isoformat(),
                "offer_from": _iso(f.offer_from),
                "begins": _iso(f.begins),
                "finishes": _iso(f.finishes),
                "queued_minutes": _minutes(f.queued),
                "slack_minutes": _minutes(f.slack),
                "attempts": f.attempts,
                "outlook": f.outlook.value,
                "late_notice": f.late_notice,
                "before_report": f.before_report,
            }
            for f in report.forecasts
        ],
        "exclusions": None
        if report.exclusions is None
        else [
            {
                "kind": rule.kind,
                "position": rule.position,
                "occurrences": rule.occurrences,
                "series": rule.series,
            }
            for rule in report.exclusions
        ],
        "exclusions_unmatched": report.exclusions_unmatched,
        "exclusions_ambiguous": report.exclusions_ambiguous,
        "set_aside": [
            {"meeting_id": meeting_id, "reason": why.value} for meeting_id, why in report.set_aside
        ],
        "held": [
            {"job_id": job_id, "meeting_id": meeting_id, "reasons": list(reasons)}
            for job_id, meeting_id, reasons in report.held
        ],
        "elapsed_jobs": report.elapsed_jobs,
        "begun": report.begun,
        "interrupted": report.interrupted,
        "peak_planned": report.peak_planned,
        "peak_demand": report.peak_demand,
        "research_slots": report.research_slots,
        "longest_render_minutes": report.longest_render_minutes,
        "measured": {
            "roster_seconds": round(report.elapsed.roster_seconds, 4),
            "total_seconds": round(report.elapsed.total_seconds, 4),
        },
    }


def _print(document: Mapping[str, object]) -> None:
    print(json.dumps(document, sort_keys=True), flush=True)


def main(argv: Sequence[str] | None = None) -> int:
    argparse.ArgumentParser(
        prog="prep_dispatch_report", description=(__doc__ or "").split("\n")[0]
    ).parse_args(argv)
    try:
        settings = load_settings()
        settings.prep_dispatch_excluded()
    except SettingsError:
        _print({"refused": "settings"})
        return 1
    engine = create_database_engine(settings.parsed_database_url(), statement_timeout_ms=30_000)
    try:
        with single_flight(engine, key=PREP_DISPATCH_REPORT_LOCK_KEY) as held:
            if not held:
                _print({"refused": "lock_held"})
                return 1
            service = prep_dispatch_report(settings, engine, local_principal().principal_id)
            report = service.run()
    except LedgerInUseError:
        _print({"refused": "ledger_in_use"})
        return 1
    except Exception:
        # Never a traceback: a driver error can quote a row.
        _print({"refused": "run_failed"})
        return 1
    finally:
        engine.dispose()
    _print(report_document(report))
    return 3 if report.faults else 0


if __name__ == "__main__":  # pragma: no cover - the command line
    raise SystemExit(main())

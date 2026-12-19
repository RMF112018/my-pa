"""WP-PDI-5: the document family and relation pass composition and its operator CLI.

```text
PYTHONPATH=src python -m my_pa.bootstrap.project_document_relations status [--project-id PRJ]
PYTHONPATH=src python -m my_pa.bootstrap.project_document_relations run-once --dry-run \\
    [--project-id PRJ]
PYTHONPATH=src python -m my_pa.bootstrap.project_document_relations run-once \\
    --expected-database NAME
PYTHONPATH=src python -m my_pa.bootstrap.project_document_relations rebuild \\
    --project-id PRJ --expected-database NAME
```

An operator command, not a capability: no MCP client can reach it. The cycles
plane composes the same `ProjectDocumentRelationPass` (`apps/worker.py`) only
while `MY_PA_PDI_RELATIONS_ENABLED` is on (default off).

* `status` prints, per registered project (or the one named), its relation
  readiness, the stored last pass (outcome, times, rules version, sizes) and
  its sweep's progress (`sweep`: `complete` or `resuming`; the versions and
  native records current and still to read). Ids and counts only.
* `run-once --dry-run` derives the sweep's next window (paced like a pass) and
  prints the counts; it writes nothing and needs no lock.
* `run-once` is one pass now under the step's lock (`lock_held` while the
  cycle step holds it); a project whose last sweep is complete and unchanged
  is skipped, and an unfinished sweep resumes (WP-PDI-24).
* `rebuild --project-id` re-derives one project even when its inputs are
  unchanged (never deletes: stale and rejected rows stay as history).

Every command that writes refuses `target_mismatch` unless `--expected-database`
names the configured database. The Principal is the local operator
(`local_principal`). Exit `0` done, `1` refused, `2` usage. Any failure prints a
closed code only: no traceback and no database error text. No model is called.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from datetime import datetime
from typing import Final

from sqlalchemy import Engine

from my_pa.application.project_document_relations import (
    PassReport,
    ProjectDocumentRelationPass,
    RelationPassLockedError,
    RelationSettings,
    RelationStore,
)
from my_pa.bootstrap.gateway import local_principal
from my_pa.bootstrap.settings import Settings, load_settings
from my_pa.domain.common.time import utc_now
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.jobs.cycle_scheduler import advisory_lock_key, single_flight
from my_pa.infrastructure.persistence.project_document_relations import (
    SqlProjectDocumentRelations,
)

__all__ = [
    "PDI_RELATIONS_LOCK_KEY",
    "main",
    "relation_pass",
    "relation_settings",
    "report_document",
]

#: The session advisory-lock key the cycle step and `run-once` / `rebuild` contend for.
PDI_RELATIONS_LOCK_KEY: Final = advisory_lock_key(b"my-pa-pdi-relations")


def relation_settings(settings: Settings) -> RelationSettings:
    """The step's switch, pacing and read windows from the `MY_PA_PDI_RELATIONS_*`
    settings."""
    return RelationSettings(
        enabled=settings.pdi_relations_enabled,
        seconds=settings.pdi_relations_seconds,
        max_documents=settings.pdi_relations_max_documents,
        max_chars_per_document=settings.pdi_relations_max_chars_per_document,
        max_total_chars=settings.pdi_relations_max_total_chars,
        max_native_per_kind=settings.pdi_relations_max_native_per_kind,
        max_native_chars=settings.pdi_relations_max_native_chars,
        max_seconds=settings.pdi_relations_max_seconds,
    )


def _sessions(engine: Engine) -> Callable[[], AbstractContextManager[RelationStore]]:
    @contextmanager
    def session() -> Iterator[RelationStore]:
        with engine.begin() as connection:
            yield SqlProjectDocumentRelations(connection)

    return session


def relation_pass(
    settings: Settings,
    engine: Engine,
    *,
    clock: Callable[[], datetime] = utc_now,
) -> ProjectDocumentRelationPass:
    """The relation pass over `engine`."""
    return ProjectDocumentRelationPass(
        session=_sessions(engine),
        settings=relation_settings(settings),
        clock=clock,
        lock=lambda: single_flight(engine, key=PDI_RELATIONS_LOCK_KEY),
    )


def report_document(report: PassReport) -> dict[str, object]:
    """The ids-and-counts document a pass prints or logs (units it found
    unreadable are named, WP-PDI-24)."""
    return {
        "outcome": report.outcome,
        "rules_version": report.rules_version,
        "projects": report.projects,
        "counts": dict(sorted(report.counts.items())),
        "project_outcomes": dict(sorted(report.outcomes.items())),
        "dry_run": report.dry_run,
        # Present only when a unit was unreadable: opaque ids, never text.
        **(
            {"unreadable": {p: list(ids) for p, ids in sorted(report.unreadable.items())}}
            if report.unreadable
            else {}
        ),
    }


def _print(document: Mapping[str, object]) -> None:
    print(json.dumps(document, sort_keys=True, default=str), flush=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="project_document_relations", description=(__doc__ or "").split("\n")[0]
    )
    commands = parser.add_subparsers(dest="command", required=True)
    status = commands.add_parser("status", help="readiness and the last pass per project")
    status.add_argument("--project-id")
    run = commands.add_parser("run-once", help="one pass now, or a dry run")
    run.add_argument("--project-id")
    mode = run.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--expected-database")
    rebuild = commands.add_parser("rebuild", help="re-derive one project even if unchanged")
    rebuild.add_argument("--project-id", required=True)
    rebuild.add_argument("--expected-database", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    settings = load_settings()
    expected = getattr(args, "expected_database", None)
    if expected is not None and settings.parsed_database_url().database != expected:
        _print({"refused": "target_mismatch"})
        return 1
    principal = local_principal().principal_id
    engine = create_database_engine(settings.parsed_database_url(), statement_timeout_ms=300_000)
    try:
        return _command(args, settings, engine, principal)
    except RelationPassLockedError:
        _print({"refused": "lock_held"})
        return 1
    except Exception:
        # Never a traceback: a driver error can quote a value. One closed code.
        _print({"refused": "run_failed"})
        return 1
    finally:
        engine.dispose()


def _command(args: argparse.Namespace, settings: Settings, engine: Engine, principal: str) -> int:
    service = relation_pass(settings, engine)
    if args.command == "status":
        _print(
            {
                "switch": settings.pdi_relations_enabled,
                "projects": service.status(principal, args.project_id),
            }
        )
        return 0
    if args.command == "rebuild":
        report = service.run_exclusive(principal, project_id=args.project_id, force=True)
        if report.projects == 0:
            _print({"refused": "not_found"})
            return 1
    elif args.dry_run:
        report = service.run(principal, project_id=args.project_id, dry_run=True)
    else:
        report = service.run_exclusive(principal, project_id=args.project_id)
    _print({"switch": settings.pdi_relations_enabled, **report_document(report)})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

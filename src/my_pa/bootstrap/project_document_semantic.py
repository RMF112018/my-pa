"""WP-PDI-4: the PDI passage semantic index composition and its operator CLI.

```text
PYTHONPATH=src python -m my_pa.bootstrap.project_document_semantic status [--project-id PRJ]
PYTHONPATH=src python -m my_pa.bootstrap.project_document_semantic run-once --dry-run
PYTHONPATH=src python -m my_pa.bootstrap.project_document_semantic run-once \\
    --expected-database NAME
PYTHONPATH=src python -m my_pa.bootstrap.project_document_semantic enable \\
    --project-id PRJ --expected-database NAME
PYTHONPATH=src python -m my_pa.bootstrap.project_document_semantic disable \\
    --project-id PRJ --expected-database NAME
PYTHONPATH=src python -m my_pa.bootstrap.project_document_semantic purge \\
    --project-id PRJ --expected-database NAME
```

An operator command, not a capability: no MCP client can reach it. The cycles
plane composes the same `ProjectDocumentSemanticIndex` (`apps/worker.py`).

* `status` prints, per project ever enabled (or the one named), its readiness,
  live eligible and indexed passage counts under the configured model, and the
  stored last pass (outcome, model, runtime version, index version, times).
  Ids and counts only. It reads no model.
* `run-once --dry-run` prints what one pass would embed within the budget
  (sources current, pending, vanished, planned; chunks and characters) and
  writes nothing and calls no model. It needs no lock.
* `run-once` is one pass now under the step's lock (`lock_held` while the
  cycle step holds it). It needs `MY_PA_LOCAL_MODEL_ENABLED` (the configured
  model), not `MY_PA_PDI_SEMANTIC_ENABLED`.
* `enable` / `disable` set one owned, registered project's enablement.
* `purge` deletes one disabled project's passage chunk rows (every model) and
  its state row, under the step's lock; it refuses `still_enabled` while the
  project is enabled, `not_found` without a state row, `lock_held` during a
  pass. With the switch off, rows already built stay (unserved) until purged,
  and any remaining state row or passage chunk row blocks the downgrade of
  revision `5d8b1f3a6c92`.

Every command that writes refuses `target_mismatch` unless `--expected-database`
names the configured database. The Principal is the local operator
(`local_principal`). Exit `0` done, `1` refused, `2` usage. Any failure prints a
closed code only: no traceback and no database error text.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from datetime import datetime
from typing import Final

from sqlalchemy import Engine

from my_pa.application.project_document_semantic import (
    ProjectDocumentSemanticIndex,
    SemanticIndexLockedError,
    SemanticIndexSettings,
    SemanticPassFailedError,
    SemanticStateStore,
)
from my_pa.bootstrap.gateway import local_principal
from my_pa.bootstrap.local_model import local_model
from my_pa.bootstrap.settings import Settings, load_settings
from my_pa.domain.common.time import utc_now
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.jobs.cycle_scheduler import advisory_lock_key, single_flight
from my_pa.infrastructure.persistence.embedding_chunks import SqlChunkRepository
from my_pa.infrastructure.persistence.project_document_semantic import (
    SqlProjectDocumentSemanticStore,
)

__all__ = [
    "PDI_SEMANTIC_LOCK_KEY",
    "main",
    "semantic_passage_index",
    "semantic_settings",
]

#: The session advisory-lock key the cycle step and `run-once` contend for.
PDI_SEMANTIC_LOCK_KEY: Final = advisory_lock_key(b"my-pa-pdi-semantic")


def semantic_settings(settings: Settings) -> SemanticIndexSettings:
    """The step's switch and budgets from the `MY_PA_PDI_SEMANTIC_*` settings."""
    return SemanticIndexSettings(
        enabled=settings.pdi_semantic_enabled and settings.local_model_enabled,
        seconds=settings.pdi_semantic_seconds,
        max_passages=settings.pdi_semantic_max_passages,
        max_chars=settings.pdi_semantic_max_chars,
        max_seconds=settings.pdi_semantic_max_seconds,
    )


def _chunk_sessions(engine: Engine) -> Callable[[], AbstractContextManager[SqlChunkRepository]]:
    @contextmanager
    def session() -> Iterator[SqlChunkRepository]:
        with engine.begin() as connection:
            yield SqlChunkRepository(connection)

    return session


def _state_sessions(engine: Engine) -> Callable[[], AbstractContextManager[SemanticStateStore]]:
    @contextmanager
    def session() -> Iterator[SemanticStateStore]:
        with engine.begin() as connection:
            yield SqlProjectDocumentSemanticStore(connection)

    return session


def semantic_passage_index(
    settings: Settings,
    engine: Engine,
    *,
    clock: Callable[[], datetime] = utc_now,
) -> ProjectDocumentSemanticIndex:
    """The PDI semantic index over `engine`, with the configured local model if enabled."""
    return ProjectDocumentSemanticIndex(
        chunk_session=_chunk_sessions(engine),
        state_session=_state_sessions(engine),
        model=local_model(settings) if settings.local_model_enabled else None,
        model_name=settings.local_model_embed_model,
        settings=semantic_settings(settings),
        clock=clock,
        lock=lambda: single_flight(engine, key=PDI_SEMANTIC_LOCK_KEY),
    )


def _print(document: Mapping[str, object]) -> None:
    print(json.dumps(document, sort_keys=True, default=str), flush=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="project_document_semantic", description=(__doc__ or "").split("\n")[0]
    )
    commands = parser.add_subparsers(dest="command", required=True)
    status = commands.add_parser("status", help="readiness and the last pass per project")
    status.add_argument("--project-id")
    run = commands.add_parser("run-once", help="one pass now, or a dry run")
    mode = run.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--expected-database")
    for name in ("enable", "disable"):
        toggle = commands.add_parser(name, help=f"{name} one project's semantic index")
        toggle.add_argument("--project-id", required=True)
        toggle.add_argument("--expected-database", required=True)
    purge = commands.add_parser(
        "purge", help="delete a disabled project's chunk rows and state row"
    )
    purge.add_argument("--project-id", required=True)
    purge.add_argument("--expected-database", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    settings = load_settings()
    expected = getattr(args, "expected_database", None)
    if expected is not None and settings.parsed_database_url().database != expected:
        _print({"refused": "target_mismatch"})
        return 1
    principal = local_principal().principal_id
    engine = create_database_engine(settings.parsed_database_url(), statement_timeout_ms=120_000)
    try:
        return _command(args, settings, engine, principal)
    except SemanticIndexLockedError:
        _print({"refused": "lock_held"})
        return 1
    except SemanticPassFailedError as failure:
        # WP-PDI-13: the stage, error class and closed cause; never the message.
        _print(
            {
                "refused": "run_failed",
                "stage": failure.stage,
                "error": failure.error,
                "cause": failure.cause,
                "recorded": failure.recorded,
            }
        )
        return 1
    except Exception as exc:
        # Never a traceback: a driver error can quote a value. One closed code.
        _print({"refused": "run_failed", "error": type(exc).__name__[:64]})
        return 1
    finally:
        engine.dispose()


def _command(args: argparse.Namespace, settings: Settings, engine: Engine, principal: str) -> int:
    service = semantic_passage_index(settings, engine)
    if args.command == "status":
        _print(
            {
                "switch": settings.pdi_semantic_enabled,
                "model": service.model_name,
                "projects": [
                    {
                        "project_id": found.project_id,
                        "readiness": found.readiness.value,
                        "eligible_passages": found.coverage.eligible,
                        "indexed_passages": found.coverage.indexed,
                        "enabled": found.state is not None and found.state.enabled,
                        "last_pass_utc": None if found.state is None else found.state.last_pass_at,
                        "last_outcome": None if found.state is None else found.state.last_outcome,
                        "last_success_utc": None
                        if found.state is None
                        else found.state.last_success_at,
                        "runtime_version": None
                        if found.state is None
                        else found.state.runtime_version,
                        "index_version": None if found.state is None else found.state.index_version,
                    }
                    for found in service.status(principal, args.project_id)
                ],
            }
        )
        return 0
    if args.command in ("enable", "disable"):
        enabled = args.command == "enable"
        if not service.set_enabled(principal, args.project_id, enabled=enabled):
            _print({"refused": "not_found"})
            return 1
        _print({"project_id": args.project_id, "enabled": enabled})
        return 0
    if args.command == "purge":
        purged = service.purge(principal, args.project_id)
        if isinstance(purged, str):
            _print({"refused": purged})
            return 1
        _print({"project_id": args.project_id, "chunk_rows": purged[0], "state_rows": purged[1]})
        return 0
    if not args.dry_run and not settings.local_model_enabled:
        _print({"refused": "model_not_configured"})
        return 1
    report = (
        service.run(principal, dry_run=True) if args.dry_run else service.run_exclusive(principal)
    )
    _print(
        {
            "outcome": report.outcome,
            "model": report.model,
            "index_version": report.index_version,
            "projects": report.projects,
            "counts": dict(sorted(report.counts.items())),
            "project_outcomes": dict(sorted(report.outcomes.items())),
            "dry_run": report.dry_run,
        }
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

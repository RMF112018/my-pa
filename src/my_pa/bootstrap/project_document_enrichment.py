"""EIX-1: the whole-document enrichment composition and its operator CLI (PDI 7b).

```text
PYTHONPATH=src python -m my_pa.bootstrap.project_document_enrichment status [--project-id PRJ]
PYTHONPATH=src python -m my_pa.bootstrap.project_document_enrichment run-once --dry-run
PYTHONPATH=src python -m my_pa.bootstrap.project_document_enrichment run-once \\
    --expected-database NAME
```

An operator command, not a capability: no MCP client can reach it. The cycles
plane composes the same `ProjectDocumentEnrichment` (`apps/worker.py`).

* `status` prints, per enabled mirror library, the stably hashed files by
  enrichment job status, by model stage and by coverage (`complete`, `partial`,
  `unread`), then the totals and the budgets (enricher and prompt versions, the
  judge model's name and the pass budgets). Ids and counts only.
* `run-once --dry-run` prints what one pass would enqueue and enrich (in pick
  order: project, drive, extractor, status, chunks read, priority), with the
  budgets. It writes nothing, calls no model and needs no lock.
* `run-once` is one pass now, under the step's lock (`lock_held` while the
  cycle step holds it). It does not need `MY_PA_PDI_ENRICHMENT_ENABLED`, but it
  does need `MY_PA_LOCAL_MODEL_ENABLED`: every enrichment is the local model's
  (`model_disabled` otherwise; there is no other model to fall back to).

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
from sqlalchemy.exc import SQLAlchemyError

from my_pa.application.project_document_enrichment import (
    EnrichmentLockedError,
    EnrichmentSettings,
    EnrichmentStore,
    ProjectDocumentEnrichment,
)
from my_pa.bootstrap.gateway import local_principal
from my_pa.bootstrap.local_model import local_model
from my_pa.bootstrap.settings import Settings, load_settings
from my_pa.contracts.local_model import (
    EmbedRequest,
    EmbedResult,
    JudgeRequest,
    JudgeResult,
    LocalModelPort,
    LocalModelUnavailable,
)
from my_pa.domain.common.time import utc_now
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.jobs.cycle_scheduler import advisory_lock_key, single_flight
from my_pa.infrastructure.persistence.project_document_enrichment import (
    SqlProjectDocumentEnrichmentStore,
)

__all__ = [
    "PDI_ENRICHMENT_LOCK_KEY",
    "EnrichmentStoreError",
    "enrichment_sessions",
    "enrichment_settings",
    "main",
    "project_document_enrichment",
]

#: The session advisory-lock key the cycle step and `run-once` contend for.
PDI_ENRICHMENT_LOCK_KEY: Final = advisory_lock_key(b"my-pa-pdi-enrichment")


class EnrichmentStoreError(Exception):
    """The enrichment store failed. Raised in place of the driver's error, never chained."""


class _NoModel:
    """The local model switched off: never available, never called (status, dry runs)."""

    def available(self, *, fresh: bool = False) -> bool:
        return False

    def embed(self, request: EmbedRequest) -> EmbedResult:
        raise LocalModelUnavailable("local_model_disabled")

    def judge(self, request: JudgeRequest) -> JudgeResult:
        raise LocalModelUnavailable("local_model_disabled")


def enrichment_sessions(
    engine: Engine,
) -> Callable[[], AbstractContextManager[EnrichmentStore]]:
    """One transaction per session over the enrichment, extraction and mirror tables."""

    @contextmanager
    def session() -> Iterator[EnrichmentStore]:
        try:
            with engine.begin() as connection:
                yield SqlProjectDocumentEnrichmentStore(connection)
        except SQLAlchemyError:
            raise EnrichmentStoreError("store_failed") from None

    return session


def enrichment_settings(settings: Settings) -> EnrichmentSettings:
    """The pass budgets from the `MY_PA_PDI_ENRICHMENT_*` settings."""
    return EnrichmentSettings(
        max_documents=settings.pdi_enrichment_max_documents,
        max_calls=settings.pdi_enrichment_max_calls,
        max_seconds=float(settings.pdi_enrichment_max_seconds),
        chunk_chars=settings.pdi_enrichment_chunk_chars,
        max_calls_per_document=settings.pdi_enrichment_max_calls_per_document,
        max_chunks_per_document=settings.pdi_enrichment_max_chunks_per_document,
        num_ctx=settings.pdi_enrichment_num_ctx,
        model_call_seconds=float(settings.local_model_timeout_s),
        judge_model=settings.local_model_judge_model,
        extended_formats=settings.pdi_extraction_extended_formats_enabled,
    )


def project_document_enrichment(
    settings: Settings,
    engine: Engine,
    *,
    clock: Callable[[], datetime] = utc_now,
    model: LocalModelPort | None = None,
) -> ProjectDocumentEnrichment:
    """The enrichment service over the local model (none reachable while it is off)."""
    if model is None:
        model = local_model(settings) if settings.local_model_enabled else _NoModel()
    return ProjectDocumentEnrichment(
        sessions=enrichment_sessions(engine),
        model=model,
        settings=enrichment_settings(settings),
        clock=clock,
        lock=lambda: single_flight(engine, key=PDI_ENRICHMENT_LOCK_KEY),
    )


def _print(document: Mapping[str, object]) -> None:
    print(json.dumps(document, sort_keys=True, default=str), flush=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="project_document_enrichment", description=(__doc__ or "").split("\n")[0]
    )
    commands = parser.add_subparsers(dest="command", required=True)
    status = commands.add_parser("status", help="files by enrichment state per library")
    status.add_argument("--project-id")
    run = commands.add_parser("run-once", help="one pass now, or a dry run")
    mode = run.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--expected-database")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    settings = load_settings()
    expected = getattr(args, "expected_database", None)
    if expected is not None and settings.parsed_database_url().database != expected:
        _print({"refused": "target_mismatch"})
        return 1
    if expected is not None and not settings.local_model_enabled:
        _print({"refused": "model_disabled"})
        return 1
    principal = local_principal().principal_id
    engine = create_database_engine(settings.parsed_database_url(), statement_timeout_ms=120_000)
    try:
        return _command(args, settings, engine, principal)
    except EnrichmentLockedError:
        _print({"refused": "lock_held"})
        return 1
    except Exception:
        # Never a traceback: a driver or parser error can quote a value. One closed code.
        _print({"refused": "run_failed"})
        return 1
    finally:
        engine.dispose()


def _command(args: argparse.Namespace, settings: Settings, engine: Engine, principal: str) -> int:
    service = project_document_enrichment(settings, engine)
    if args.command == "status":
        _print(service.status(principal, args.project_id))
        return 0
    report = (
        service.run(principal, dry_run=True) if args.dry_run else service.run_exclusive(principal)
    )
    document: dict[str, object] = {
        "counts": dict(sorted(report.counts.items())),
        "budgets": report.budgets,
    }
    if args.dry_run:
        document.update(dry_run=True, would_enrich=report.plan)
    _print(document)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

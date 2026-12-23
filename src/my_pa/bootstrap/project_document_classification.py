"""WP-PDI-11: the native classification composition and its operator CLI.

```text
PYTHONPATH=src python -m my_pa.bootstrap.project_document_classification status [--project-id PRJ]
PYTHONPATH=src python -m my_pa.bootstrap.project_document_classification run-once --dry-run
PYTHONPATH=src python -m my_pa.bootstrap.project_document_classification run-once \\
    --expected-database NAME
PYTHONPATH=src python -m my_pa.bootstrap.project_document_classification load-csi \\
    --file PATH|- --edition masterformat-2016 --expected-database NAME
```

An operator command, not a capability: no MCP client can reach it. The cycles
plane composes the same `ProjectDocumentClassification` (`apps/worker.py`).

* `status` prints, per enabled mirror library, the stably hashed files by
  classification job status, by classification state (`content_classified`,
  `unresolved`, `path_fallback`, `unsupported`) and by model stage, then the
  totals and the budgets (classifier and prompt versions, the judge model's
  name and whether the model stage is on). Ids and counts only.
* `run-once --dry-run` prints what one pass would enqueue and classify (in pick
  order: project, drive, extractor, stage, priority), with the budgets. It
  writes nothing, calls no model and needs no lock.
* `run-once` is one pass now, under the step's lock (`lock_held` while the
  cycle step holds it). It does not need `MY_PA_PDI_CLASSIFICATION_ENABLED`; the
  model stage runs only when `MY_PA_PDI_CLASSIFICATION_MODEL_ENABLED` (and so
  `MY_PA_LOCAL_MODEL_ENABLED`) is on.

* `load-csi` (WP-NIX-5) validates the owner's MasterFormat file (`--file`, or
  `-` for standard input, so it can be piped into a container) and writes it as
  one edition of `masterformat_editions` / `masterformat_codes`, replacing an
  earlier load of the same edition in one transaction. It prints the edition,
  the file's SHA-256 and the code count; a file that fails validation is
  refused with a closed code (`csi_<code>`) and nothing is written. The
  classifier reads the most recently loaded edition at the start of each pass;
  until one is loaded it produces no CSI value.

Every command that writes refuses `target_mismatch` unless `--expected-database`
names the configured database. The Principal is the local operator
(`local_principal`). Exit `0` done, `1` refused, `2` usage. Any failure prints a
closed code only: no traceback and no database error text.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from datetime import datetime
from pathlib import Path
from typing import Final

from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from my_pa.application.project_document_classification import (
    ClassificationLockedError,
    ClassificationSettings,
    ClassificationStore,
    ProjectDocumentClassification,
)
from my_pa.bootstrap.gateway import local_principal
from my_pa.bootstrap.local_model import local_model
from my_pa.bootstrap.settings import Settings, load_settings
from my_pa.contracts.local_model import LocalModelPort
from my_pa.domain.common.time import utc_now
from my_pa.domain.project_documents.classification_model import ModelLimits
from my_pa.domain.project_documents.csi_catalog import CatalogError, parse_catalog_csv
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.jobs.cycle_scheduler import advisory_lock_key, single_flight
from my_pa.infrastructure.persistence.masterformat import replace_catalog
from my_pa.infrastructure.persistence.project_document_classification import (
    SqlProjectDocumentClassificationStore,
)

__all__ = [
    "PDI_CLASSIFICATION_LOCK_KEY",
    "ClassificationStoreError",
    "classification_sessions",
    "classification_settings",
    "main",
    "project_document_classification",
]

#: The session advisory-lock key the cycle step and `run-once` contend for.
PDI_CLASSIFICATION_LOCK_KEY: Final = advisory_lock_key(b"my-pa-pdi-classification")


class ClassificationStoreError(Exception):
    """The classification store failed. Raised in place of the driver's error, never chained."""


def classification_sessions(
    engine: Engine,
) -> Callable[[], AbstractContextManager[ClassificationStore]]:
    """One transaction per session over the classification, extraction and mirror tables."""

    @contextmanager
    def session() -> Iterator[ClassificationStore]:
        try:
            with engine.begin() as connection:
                yield SqlProjectDocumentClassificationStore(connection)
        except SQLAlchemyError:
            raise ClassificationStoreError("store_failed") from None

    return session


def classification_settings(settings: Settings) -> ClassificationSettings:
    """The pass budgets and model stage from the `MY_PA_PDI_CLASSIFICATION_*` settings."""
    return ClassificationSettings(
        max_documents=settings.pdi_classification_max_documents,
        max_seconds=float(settings.pdi_classification_max_seconds),
        max_scan_chars=settings.pdi_classification_max_scan_chars,
        model_enabled=settings.pdi_classification_model_enabled,
        model_max_documents=settings.pdi_classification_model_max_documents,
        model_call_seconds=float(settings.local_model_timeout_s),
        model_limits=ModelLimits(
            first_passages=settings.pdi_classification_model_first_passages,
            max_passages=settings.pdi_classification_model_max_passages,
            max_passage_chars=settings.pdi_classification_model_max_passage_chars,
            max_chars=settings.pdi_classification_model_max_chars,
        ),
        judge_model=settings.local_model_judge_model,
        extended_formats=settings.pdi_extraction_extended_formats_enabled,
    )


def project_document_classification(
    settings: Settings,
    engine: Engine,
    *,
    clock: Callable[[], datetime] = utc_now,
    model: LocalModelPort | None = None,
) -> ProjectDocumentClassification:
    """The classification service; the local model only when its stage is switched on."""
    if model is None and settings.pdi_classification_model_enabled:
        model = local_model(settings)
    return ProjectDocumentClassification(
        sessions=classification_sessions(engine),
        model=model,
        settings=classification_settings(settings),
        clock=clock,
        lock=lambda: single_flight(engine, key=PDI_CLASSIFICATION_LOCK_KEY),
    )


def _print(document: Mapping[str, object]) -> None:
    print(json.dumps(document, sort_keys=True, default=str), flush=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="project_document_classification", description=(__doc__ or "").split("\n")[0]
    )
    commands = parser.add_subparsers(dest="command", required=True)
    status = commands.add_parser("status", help="files by classification state per library")
    status.add_argument("--project-id")
    run = commands.add_parser("run-once", help="one pass now, or a dry run")
    mode = run.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--expected-database")
    load = commands.add_parser("load-csi", help="load the owner's MasterFormat file")
    load.add_argument("--file", required=True)
    load.add_argument("--edition", required=True)
    load.add_argument("--expected-database", required=True)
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
    except ClassificationLockedError:
        _print({"refused": "lock_held"})
        return 1
    except Exception:
        # Never a traceback: a driver or parser error can quote a value. One closed code.
        _print({"refused": "run_failed"})
        return 1
    finally:
        engine.dispose()


def _load_csi(args: argparse.Namespace, engine: Engine) -> int:
    raw = sys.stdin.buffer.read() if args.file == "-" else Path(args.file).read_bytes()
    try:
        catalog = parse_catalog_csv(raw, args.edition)
    except CatalogError as error:
        _print({"refused": f"csi_{error}"})
        return 1
    with engine.begin() as connection:
        count = replace_catalog(connection, catalog, utc_now())
    _print({"edition": catalog.edition, "source_sha256": catalog.source_sha256, "codes": count})
    return 0


def _command(args: argparse.Namespace, settings: Settings, engine: Engine, principal: str) -> int:
    if args.command == "load-csi":
        return _load_csi(args, engine)
    service = project_document_classification(settings, engine)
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
        document.update(dry_run=True, would_classify=report.plan)
    _print(document)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

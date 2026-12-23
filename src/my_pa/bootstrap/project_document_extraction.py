"""WP-PDI-10: the native extraction composition and its operator CLI.

```text
PYTHONPATH=src python -m my_pa.bootstrap.project_document_extraction status [--project-id PRJ]
PYTHONPATH=src python -m my_pa.bootstrap.project_document_extraction run-once --dry-run
PYTHONPATH=src python -m my_pa.bootstrap.project_document_extraction run-once \\
    --expected-database NAME
```

An operator command, not a capability: no MCP client can reach it. The cycles
plane composes the same `ProjectDocumentExtraction` (`apps/worker.py`).

* `status` prints, per enabled mirror library, the files observed, those
  awaiting a stable hash, and the files by extraction job status under the
  current profiles; then the totals, the resumable documents and their pending
  pages (WP-PDI-20), and the budgets (including whether an OCR
  engine is installed, and its version). Ids and counts only.
* `run-once --dry-run` prints what one pass would enqueue (by status) and
  extract (in pick order, up to `MAX_FILES`: project, drive, extractor, size,
  priority, retry), with the budgets. It writes nothing, reads no file and
  needs no lock.
* `run-once` is one pass now, under the step's lock (`lock_held` while the
  cycle step holds it). It does not need `MY_PA_PDI_EXTRACTION_ENABLED`.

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
from pathlib import Path
from typing import Final

from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from my_pa.application.project_document_extraction import (
    ExtractionLockedError,
    ExtractionSettings,
    ExtractionStore,
    ProjectDocumentExtraction,
)
from my_pa.bootstrap.communications_ingest import ingest_workspace_stores
from my_pa.bootstrap.gateway import local_principal
from my_pa.bootstrap.project_document_mirror import root_priority
from my_pa.bootstrap.settings import Settings, load_settings
from my_pa.domain.common.time import utc_now
from my_pa.domain.project_documents.extraction import ExtractionLimits
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.document_extraction.isolated import (
    CHILD_STALL_MARGIN_SECONDS,
    ChildLimits,
    IsolatedExtractors,
)
from my_pa.infrastructure.document_extraction.passwords import PasswordFile
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch
from my_pa.infrastructure.document_extraction.tesseract import TesseractOcr
from my_pa.infrastructure.jobs.cycle_scheduler import advisory_lock_key, single_flight
from my_pa.infrastructure.persistence.project_document_extraction import (
    SqlProjectDocumentExtractionStore,
)

__all__ = [
    "PDI_EXTRACTION_LOCK_KEY",
    "ExtractionStoreError",
    "child_limits",
    "extraction_sessions",
    "extraction_settings",
    "main",
    "native_extractors",
    "project_document_extraction",
]

#: The session advisory-lock key the cycle step and `run-once` contend for.
PDI_EXTRACTION_LOCK_KEY: Final = advisory_lock_key(b"my-pa-pdi-extraction")


class ExtractionStoreError(Exception):
    """The extraction store failed. Raised in place of the driver's error, never chained."""


def extraction_sessions(engine: Engine) -> Callable[[], AbstractContextManager[ExtractionStore]]:
    """One transaction per session over the extraction, mirror and catalog tables."""

    @contextmanager
    def session() -> Iterator[ExtractionStore]:
        try:
            with engine.begin() as connection:
                yield SqlProjectDocumentExtractionStore(connection)
        except SQLAlchemyError:
            raise ExtractionStoreError("store_failed") from None

    return session


def extraction_settings(settings: Settings) -> ExtractionSettings:
    """The pass budgets and per-document limits from the `MY_PA_PDI_EXTRACTION_*` settings."""
    return ExtractionSettings(
        max_files=settings.pdi_extraction_max_files,
        max_bytes=settings.pdi_extraction_max_bytes,
        max_pages=settings.pdi_extraction_max_pages,
        max_ocr_pages=settings.pdi_extraction_max_ocr_pages,
        max_seconds=float(settings.pdi_extraction_max_seconds),
        max_file_bytes=settings.pdi_extraction_max_file_bytes,
        paged_max_file_bytes=settings.pdi_extraction_paged_max_file_bytes,
        checkpoint_pages=settings.pdi_extraction_checkpoint_pages,
        child_ceiling_seconds=child_limits(settings).ceiling,
        resumable_ocr_share=settings.pdi_extraction_resumable_ocr_share,
        extended_formats=settings.pdi_extraction_extended_formats_enabled,
        root_priority=root_priority(settings),
        limits=ExtractionLimits(
            max_document_pages=settings.pdi_extraction_max_document_pages,
            max_document_ocr_pages=settings.pdi_extraction_max_document_ocr_pages,
            max_passages=settings.pdi_extraction_max_passages,
            max_passage_chars=settings.pdi_extraction_max_passage_chars,
            max_document_chars=settings.pdi_extraction_max_document_chars,
            ocr_dpi=settings.pdi_extraction_ocr_dpi,
            max_page_pixels=settings.pdi_extraction_max_page_pixels,
            ocr_tile_pixels=settings.pdi_extraction_ocr_tile_pixels,
            schedule_tables=int(settings.pdi_extraction_schedule_tables_enabled),
        ),
    )


def _scratch(settings: Settings) -> ProtectedScratch:
    directory = settings.pdi_extraction_scratch_dir
    return ProtectedScratch(Path(directory) if directory else None)


def _password_file(settings: Settings) -> Path | None:
    """WP-PDI-22: the owner's password file, when configured."""
    configured = settings.pdi_extraction_password_file
    return Path(configured) if configured else None


def native_extractors(settings: Settings, scratch: ProtectedScratch) -> IsolatedExtractors:
    """The native extractors, each document in its own bounded child process."""
    timeout = float(settings.pdi_extraction_ocr_timeout_seconds)
    return IsolatedExtractors(
        ocr=TesseractOcr(settings.pdi_extraction_tesseract, timeout_seconds=timeout),
        tesseract=settings.pdi_extraction_tesseract,
        ocr_timeout_seconds=timeout,
        scratch=scratch,
        child=child_limits(settings),
        password_file=_password_file(settings),
        converter_socket=settings.pdi_extraction_converter_socket,
    )


def child_limits(settings: Settings) -> ChildLimits:
    """The extraction child's bounds: its OCR window, memory, and watchdog (WP-PDI-20d B)."""
    stall = float(settings.pdi_extraction_ocr_stall_seconds)
    return ChildLimits(
        seconds=float(settings.pdi_extraction_document_seconds),
        memory_bytes=settings.pdi_extraction_child_memory_mb * 1024 * 1024,
        stall_seconds=stall + CHILD_STALL_MARGIN_SECONDS,
        work_stall_seconds=float(settings.pdi_extraction_work_stall_seconds),
        ocr_stall_seconds=stall,
        ocr_ceiling_seconds=float(settings.pdi_extraction_ocr_ceiling_seconds),
        elevated_memory_bytes=settings.pdi_extraction_elevated_memory_mb * 1024 * 1024,
        elevated_render_bytes=settings.pdi_extraction_elevated_render_mb * 1024 * 1024,
    )


def project_document_extraction(
    settings: Settings,
    engine: Engine,
    *,
    clock: Callable[[], datetime] = utc_now,
    eager: bool = False,
) -> ProjectDocumentExtraction:
    """The extraction service over the configured workspaces, bounded by settings."""
    scratch = _scratch(settings)
    password_file = _password_file(settings)
    return ProjectDocumentExtraction(
        stores=ingest_workspace_stores(settings, engine, eager=eager),
        sessions=extraction_sessions(engine),
        extractors=native_extractors(settings, scratch),
        scratch=scratch,
        settings=extraction_settings(settings),
        clock=clock,
        lock=lambda: single_flight(engine, key=PDI_EXTRACTION_LOCK_KEY),
        password_set=None if password_file is None else PasswordFile(password_file).fingerprint,
    )


def _print(document: Mapping[str, object]) -> None:
    print(json.dumps(document, sort_keys=True, default=str), flush=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="project_document_extraction", description=(__doc__ or "").split("\n")[0]
    )
    commands = parser.add_subparsers(dest="command", required=True)
    status = commands.add_parser("status", help="files by extraction status per library")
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
    principal = local_principal().principal_id
    engine = create_database_engine(settings.parsed_database_url(), statement_timeout_ms=120_000)
    try:
        return _command(args, settings, engine, principal)
    except ExtractionLockedError:
        _print({"refused": "lock_held"})
        return 1
    except Exception:
        # Never a traceback: a driver or parser error can quote a value. One closed code.
        _print({"refused": "run_failed"})
        return 1
    finally:
        engine.dispose()


def _command(args: argparse.Namespace, settings: Settings, engine: Engine, principal: str) -> int:
    service = project_document_extraction(settings, engine)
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
        document.update(dry_run=True, would_extract=report.plan)
    _print(document)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

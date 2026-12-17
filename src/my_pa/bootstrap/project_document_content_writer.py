"""WP-PDI-12: the native CONTENT writer composition and its operator CLI.

```text
PYTHONPATH=src python -m my_pa.bootstrap.project_document_content_writer status [--project-id PRJ]
PYTHONPATH=src python -m my_pa.bootstrap.project_document_content_writer run-once --dry-run \\
    [--project-id PRJ]
PYTHONPATH=src python -m my_pa.bootstrap.project_document_content_writer run-once \\
    [--project-id PRJ] --expected-database NAME
PYTHONPATH=src python -m my_pa.bootstrap.project_document_content_writer enable \\
    --project-id PRJ --expected-database NAME
PYTHONPATH=src python -m my_pa.bootstrap.project_document_content_writer disable \\
    --project-id PRJ --expected-database NAME
```

An operator command, not a capability: no MCP client can reach it. The cycles
plane composes the same `ProjectDocumentContentWriter` (`apps/worker.py`).

* `status` prints, per claimed project, the claim, last outcome, failure code
  and backoff, the last written and admitted generations, the active CONTENT
  head, items by status and reason, generations by state, object count and
  bytes and the mean build time. Ids and counts only.
* `run-once --dry-run` builds and validates what one pass would publish (per
  project: generation id, predecessor, rows, objects, bytes, operations) and
  writes nothing: no file, no row, no counter. It needs no lock.
* `run-once` is one pass now (one project with `--project-id`, even inside its
  backoff), under the step's lock (`lock_held` while the cycle step holds it).
  It does not need `MY_PA_PDI_CONTENT_WRITER_ENABLED`.
* `enable` / `disable` set the writer claim: the operator's statement that My
  PA is the single writer of that project's CONTENT head. While claimed, the
  WP-PDI-2 admission pass leaves the project's CONTENT kind to the writer.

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

from my_pa.application.file_workspace import ComposedFileWorkspace
from my_pa.application.project_document_content_writer import (
    ContentWriterLockedError,
    ContentWriterSettings,
    ContentWriterStore,
    ProjectDocumentContentWriter,
)
from my_pa.application.project_documents import (
    ProjectDocumentAdmission,
    RegistrationRefusedError,
)
from my_pa.bootstrap.gateway import composed_file_workspaces, local_principal
from my_pa.bootstrap.project_documents import admission_settings
from my_pa.bootstrap.settings import Settings, load_settings
from my_pa.contracts.ports import FileWorkspaceStore
from my_pa.domain.common.time import utc_now
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.jobs.cycle_scheduler import advisory_lock_key, single_flight
from my_pa.infrastructure.persistence.project_document_content_writer import (
    SqlProjectDocumentContentWriterStore,
)

__all__ = [
    "PDI_CONTENT_WRITER_LOCK_KEY",
    "ContentWriterStoreError",
    "content_writer_sessions",
    "content_writer_settings",
    "main",
    "project_document_content_writer",
]

#: The session advisory-lock key the cycle step and `run-once` contend for.
PDI_CONTENT_WRITER_LOCK_KEY: Final = advisory_lock_key(b"my-pa-pdi-content-writer")


class ContentWriterStoreError(Exception):
    """The writer's store failed. Raised in place of the driver's error, never chained."""


def content_writer_sessions(
    engine: Engine,
) -> Callable[[], AbstractContextManager[ContentWriterStore]]:
    """One transaction per session over the catalog and the writer's tables."""

    @contextmanager
    def session() -> Iterator[ContentWriterStore]:
        try:
            with engine.begin() as connection:
                yield SqlProjectDocumentContentWriterStore(connection)
        except SQLAlchemyError:
            raise ContentWriterStoreError("store_failed") from None

    return session


def content_writer_settings(settings: Settings) -> ContentWriterSettings:
    """The pass budgets from the `MY_PA_PDI_CONTENT_WRITER_*` settings.

    Bound to the admission's limits (`MY_PA_PDI_ADMISSION_*`): composition
    refuses (`ValueError`) a byte budget over half the admission unit budget.
    """
    admission = admission_settings(settings)
    return ContentWriterSettings(
        max_documents=settings.pdi_content_writer_max_documents,
        max_bytes=settings.pdi_content_writer_max_bytes,
        max_seconds=float(settings.pdi_content_writer_max_seconds),
        partial_republish_pages=settings.pdi_content_writer_partial_republish_pages,
        retry_base_seconds=settings.pdi_content_writer_seconds,
        workspace_id=settings.pdi_content_writer_workspace_id,
        max_unit_bytes=admission.max_unit_bytes,
        max_generations=admission.content.generations_per_pass,
        max_delta_rows=admission.content.max_delta_rows,
        content_limits=admission.content,
    )


def _workspaces(
    settings: Settings, engine: Engine, *, eager: bool
) -> tuple[Callable[[str], FileWorkspaceStore], Callable[[str], str | None]]:
    """`workspace_id -> store` and `-> write mode`, over the composed workspaces.

    Composed once, on first use (or at once with `eager`), through the
    composition root (`composed_file_workspaces`), so every containment check
    and overlap refusal holds. An unknown workspace is a `LookupError` for the store
    and `None` for the mode (which the writer refuses `workspace_not_writable`).
    """
    composed: dict[str, ComposedFileWorkspace] | None = None

    def load() -> dict[str, ComposedFileWorkspace]:
        nonlocal composed
        if composed is None:
            composed = composed_file_workspaces(settings, engine)
        return composed

    if eager:
        load()

    def store(workspace_id: str) -> FileWorkspaceStore:
        return load()[workspace_id].store

    def mode(workspace_id: str) -> str | None:
        space = load().get(workspace_id)
        return None if space is None else space.write_mode.value

    return store, mode


def project_document_content_writer(
    settings: Settings,
    engine: Engine,
    *,
    clock: Callable[[], datetime] = utc_now,
    eager: bool = False,
) -> ProjectDocumentContentWriter:
    """The writer over the configured workspaces, admitting through WP-PDI-2."""
    sessions = content_writer_sessions(engine)
    stores, write_mode = _workspaces(settings, engine, eager=eager)
    admission = ProjectDocumentAdmission(
        stores=stores,
        sessions=sessions,
        settings=admission_settings(settings),
        clock=clock,
    )
    return ProjectDocumentContentWriter(
        sessions=sessions,
        stores=stores,
        admission=admission,
        write_mode=write_mode,
        settings=content_writer_settings(settings),
        clock=clock,
        lock=lambda: single_flight(engine, key=PDI_CONTENT_WRITER_LOCK_KEY),
    )


def _print(document: Mapping[str, object]) -> None:
    print(json.dumps(document, sort_keys=True, default=str), flush=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="project_document_content_writer", description=(__doc__ or "").split("\n")[0]
    )
    commands = parser.add_subparsers(dest="command", required=True)
    status = commands.add_parser("status", help="claimed projects, generations and items")
    status.add_argument("--project-id")
    run = commands.add_parser("run-once", help="one pass now, or a dry run")
    run.add_argument("--project-id")
    mode = run.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--expected-database")
    for name in ("enable", "disable"):
        claim = commands.add_parser(name, help=f"{name} the writer claim of one project")
        claim.add_argument("--project-id", required=True)
        claim.add_argument("--expected-database", required=True)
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
    except ContentWriterLockedError:
        _print({"refused": "lock_held"})
        return 1
    except RegistrationRefusedError as refusal:
        _print({"refused": refusal.code})
        return 1
    except Exception:
        # Never a traceback: a driver or parser error can quote a value. One closed code.
        _print({"refused": "run_failed"})
        return 1
    finally:
        engine.dispose()


def _command(args: argparse.Namespace, settings: Settings, engine: Engine, principal: str) -> int:
    service = project_document_content_writer(settings, engine)
    if args.command == "status":
        _print(service.status(principal, args.project_id))
        return 0
    if args.command in ("enable", "disable"):
        service.set_claim(principal, args.project_id, enabled=args.command == "enable")
        _print({"project_id": args.project_id, "claimed": args.command == "enable"})
        return 0
    report = (
        service.run(principal, dry_run=True, project_id=args.project_id)
        if args.dry_run
        else service.run_exclusive(principal, args.project_id)
    )
    document: dict[str, object] = {
        "counts": dict(sorted(report.counts.items())),
        "measurements": report.measurements,
    }
    if args.dry_run:
        document.update(dry_run=True, would_publish=report.plan)
    _print(document)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

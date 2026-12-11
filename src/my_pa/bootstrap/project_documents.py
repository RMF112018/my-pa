"""WP-PDI-1: the Project Document Intelligence admission composition and its operator CLI.

```text
PYTHONPATH=src python -m my_pa.bootstrap.project_documents register \\
    --project-id PRJ --root RELATIVE_ROOT [--workspace mcp] --expected-database NAME
PYTHONPATH=src python -m my_pa.bootstrap.project_documents enable --project-id PRJ \\
    --kind index|enrichment --expected-database NAME
PYTHONPATH=src python -m my_pa.bootstrap.project_documents disable --project-id PRJ \\
    --kind index|enrichment --expected-database NAME
PYTHONPATH=src python -m my_pa.bootstrap.project_documents retry --project-id PRJ \\
    --kind index|enrichment --expected-database NAME
PYTHONPATH=src python -m my_pa.bootstrap.project_documents run --expected-database NAME
PYTHONPATH=src python -m my_pa.bootstrap.project_documents status --project-id PRJ
```

An operator command, not a capability: no MCP client can reach it. The cycles
plane composes the same `ProjectDocumentAdmission` (`apps/worker.py`).

* `register` validates the root's `registry.json` (it must name this project and
  this root) and the Principal's ownership, then stores the registration with
  every kind disabled. Re-running it after a producer registry revision refreshes
  the registered digest.
* `enable` / `disable` switch one kind; `retry` clears a failed kind's backoff.
* `run` is one admission pass now, under the step's lock (`lock_held` while the
  cycle step holds it). It does not need `MY_PA_PDI_ADMISSION_ENABLED`.
* `status` prints the per-kind status and coverage: ids, states and counts only.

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
from dataclasses import asdict
from datetime import datetime
from typing import Final

from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from my_pa.application.project_documents import (
    AdmissionSettings,
    ProjectDocumentAdmission,
    ProjectDocumentStore,
    ProjectStatus,
    RegistrationRefusedError,
)
from my_pa.bootstrap.communications_ingest import ingest_workspace_stores
from my_pa.bootstrap.gateway import local_principal
from my_pa.bootstrap.settings import Settings, load_settings
from my_pa.domain.common.time import utc_now
from my_pa.domain.project_documents.content import ContentLimits
from my_pa.domain.project_documents.contract import PublicationKind
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.jobs.cycle_scheduler import advisory_lock_key, single_flight
from my_pa.infrastructure.persistence.project_documents import SqlProjectDocumentStore

__all__ = [
    "PDI_ADMISSION_LOCK_KEY",
    "ProjectDocumentStoreError",
    "admission_settings",
    "main",
    "project_document_admission",
    "project_document_sessions",
    "status_payload",
]

#: The session advisory-lock key the cycle step and `run` contend for.
PDI_ADMISSION_LOCK_KEY: Final = advisory_lock_key(b"my-pa-pdi-admission")


class ProjectDocumentStoreError(Exception):
    """The catalog store failed. Raised in place of the driver's error, never chained,
    so no server detail (which can quote a value) travels further."""


def project_document_sessions(
    engine: Engine,
) -> Callable[[], AbstractContextManager[ProjectDocumentStore]]:
    """One transaction per session over the catalog tables."""

    @contextmanager
    def session() -> Iterator[ProjectDocumentStore]:
        try:
            with engine.begin() as connection:
                yield SqlProjectDocumentStore(connection)
        except SQLAlchemyError:
            raise ProjectDocumentStoreError("store_failed") from None

    return session


def project_document_admission(
    settings: Settings,
    engine: Engine,
    *,
    clock: Callable[[], datetime] = utc_now,
    eager: bool = False,
) -> ProjectDocumentAdmission:
    """The admission service over the configured workspaces, bounded by settings."""
    return ProjectDocumentAdmission(
        stores=ingest_workspace_stores(settings, engine, eager=eager),
        sessions=project_document_sessions(engine),
        settings=admission_settings(settings),
        clock=clock,
    )


def admission_settings(settings: Settings) -> AdmissionSettings:
    """The admission bounds from the `MY_PA_PDI_ADMISSION_*` settings."""
    return AdmissionSettings(
        max_artifact_bytes=settings.pdi_admission_max_artifact_bytes,
        max_unit_bytes=settings.pdi_admission_max_unit_bytes,
        max_units=settings.pdi_admission_max_units,
        retry_base_seconds=settings.pdi_admission_poll_seconds,
        content=ContentLimits(
            max_chain_depth=settings.pdi_admission_max_chain_depth,
            generations_per_pass=settings.pdi_admission_content_generations_per_pass,
        ),
    )


def status_payload(status: ProjectStatus) -> dict[str, object]:
    """The status as JSON-ready ids, states and counts."""
    kinds = {}
    for kind, value in status.kinds.items():
        fields = asdict(value)
        fields["kind"] = kind.value
        fields["pointer_state"] = value.pointer_state.value
        kinds[kind.value] = fields

    def coverage(counts: object) -> object:
        return None if counts is None else asdict(counts)  # type: ignore[call-overload]

    return {
        "project_id": status.project_id,
        "registry_revision": status.registry_revision,
        "kinds": kinds,
        "dependency_join": coverage(status.dependency_join),
        "current_join": coverage(status.current_join),
        "current_files": status.current_files,
        "presence": dict(sorted(status.presence.items())),
        "content": coverage(status.content),
    }


def _print(document: Mapping[str, object]) -> None:
    print(json.dumps(document, sort_keys=True, default=str), flush=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="project_documents", description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    register = commands.add_parser("register", help="register a project root")
    register.add_argument("--project-id", required=True)
    register.add_argument("--root", required=True)
    register.add_argument("--workspace", default="mcp")
    register.add_argument("--expected-database", required=True)
    for name in ("enable", "disable", "retry"):
        command = commands.add_parser(name, help=f"{name} one kind")
        command.add_argument("--project-id", required=True)
        command.add_argument("--kind", required=True, choices=[k.value for k in PublicationKind])
        command.add_argument("--expected-database", required=True)
    run = commands.add_parser("run", help="one admission pass now")
    run.add_argument("--expected-database", required=True)
    status = commands.add_parser("status", help="per-kind status and coverage")
    status.add_argument("--project-id", required=True)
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
    except RegistrationRefusedError as refusal:
        _print({"refused": refusal.code})
        return 1
    except Exception:
        # Never a traceback: a driver error can quote a value. One closed code instead.
        _print({"refused": "run_failed"})
        return 1
    finally:
        engine.dispose()


def _command(args: argparse.Namespace, settings: Settings, engine: Engine, principal: str) -> int:
    service = project_document_admission(settings, engine)
    if args.command == "register":
        registration = service.register(
            principal, args.project_id, workspace_id=args.workspace, project_root=args.root
        )
        _print(
            {
                "registered": registration.project_id,
                "registry_revision": registration.registry_revision,
                "registry_sha256": registration.registry_sha256,
            }
        )
        return 0
    if args.command in ("enable", "disable"):
        service.set_enabled(
            principal, args.project_id, PublicationKind(args.kind), enabled=args.command == "enable"
        )
        _print({args.command + "d": args.kind, "project_id": args.project_id})
        return 0
    if args.command == "retry":
        service.retry(principal, args.project_id, PublicationKind(args.kind))
        _print({"retry": args.kind, "project_id": args.project_id})
        return 0
    if args.command == "run":
        with single_flight(engine, key=PDI_ADMISSION_LOCK_KEY) as held:
            if not held:
                _print({"refused": "lock_held"})
                return 1
            report = service.run(principal)
        _print({"counts": dict(sorted(report.counts.items()))})
        return 0
    _print(status_payload(service.status(principal, args.project_id)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

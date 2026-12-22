"""WP-PDI-9: the project-document NAS mirror composition and its operator CLI.

```text
PYTHONPATH=src python -m my_pa.bootstrap.project_document_mirror register \\
    --project-id PRJ --drive-id DRIVE --side Team|Shared|Precon \\
    --mirror-root RELATIVE --library-subroot NAME --receipt-dir RELATIVE \\
    [--workspace work] [--source-prefix A/B] [--exclude PATTERN ...] --expected-database NAME
PYTHONPATH=src python -m my_pa.bootstrap.project_document_mirror register-native \\
    --project-id PRJ --root RELATIVE --name LABEL \\
    [--workspace mcp] [--exclude PATTERN ...] --expected-database NAME
PYTHONPATH=src python -m my_pa.bootstrap.project_document_mirror enable  \\
    --project-id PRJ --drive-id DRIVE --expected-database NAME
PYTHONPATH=src python -m my_pa.bootstrap.project_document_mirror disable \\
    --project-id PRJ --drive-id DRIVE --expected-database NAME
PYTHONPATH=src python -m my_pa.bootstrap.project_document_mirror list [--project-id PRJ]
PYTHONPATH=src python -m my_pa.bootstrap.project_document_mirror reconcile --dry-run
PYTHONPATH=src python -m my_pa.bootstrap.project_document_mirror reconcile --expected-database NAME
```

An operator command, not a capability: no MCP client can reach it. The cycles
plane composes the same `ProjectDocumentMirrors` (`apps/worker.py`).

* `register` validates the paths, that the project has a WP-PDI-1 registration,
  that its registry (re-read, digest checked) names `--drive-id` for `--side`,
  and that the library directory exists in the workspace; it stores the root
  **disabled**. Re-running it refreshes the root and keeps its switch.
  `--exclude` replaces the default exclusions (`mirror_sync.DEFAULT_EXCLUSIONS`).
* `register-native` (WP-NIX-1) registers a directory of the owner's NAS corpus
  for My PA's own index: the project must be the Principal's (no PDI
  registration, registry or receipt), the directory must exist in the
  workspace, and the root is stored **disabled** with drive id
  `nas_<32 hex>` (printed). It is never reconciled against an INDEX.
* `enable` / `disable` switch one root; disabling revokes its bindings.
* `list` prints every root with its last pass state (ids, codes, counts).
* `reconcile --dry-run` reads receipts and listings and prints what a pass would
  decide per root (coverage by status, prefix evidence); it writes nothing,
  hashes nothing and needs no lock.
* `reconcile` is one pass now, under the step's lock (`lock_held` while the
  cycle step holds it). It does not need `MY_PA_PDI_MIRROR_RECONCILE_ENABLED`.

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

from my_pa.application.project_document_mirror import (
    MirrorRefusedError,
    MirrorSettings,
    MirrorStore,
    ProjectDocumentMirrors,
)
from my_pa.bootstrap.communications_ingest import ingest_workspace_stores
from my_pa.bootstrap.gateway import local_principal
from my_pa.bootstrap.settings import Settings, load_settings
from my_pa.domain.common.time import utc_now
from my_pa.domain.project_documents.mirror_sync import DEFAULT_EXCLUSIONS
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.jobs.cycle_scheduler import advisory_lock_key, single_flight
from my_pa.infrastructure.persistence.project_document_mirror import (
    SqlProjectDocumentMirrorStore,
)

__all__ = [
    "PDI_MIRROR_LOCK_KEY",
    "MirrorStoreError",
    "main",
    "mirror_sessions",
    "mirror_settings",
    "project_document_mirrors",
    "root_priority",
]

#: The session advisory-lock key the cycle step and `reconcile` contend for.
PDI_MIRROR_LOCK_KEY: Final = advisory_lock_key(b"my-pa-pdi-mirror-reconcile")


class MirrorStoreError(Exception):
    """The mirror store failed. Raised in place of the driver's error, never chained."""


def mirror_sessions(engine: Engine) -> Callable[[], AbstractContextManager[MirrorStore]]:
    """One transaction per session over the mirror and catalog tables."""

    @contextmanager
    def session() -> Iterator[MirrorStore]:
        try:
            with engine.begin() as connection:
                yield SqlProjectDocumentMirrorStore(connection)
        except SQLAlchemyError:
            raise MirrorStoreError("store_failed") from None

    return session


def mirror_settings(settings: Settings) -> MirrorSettings:
    """The pass budgets from the `MY_PA_PDI_MIRROR_*` settings."""
    return MirrorSettings(
        max_files_hashed=settings.pdi_mirror_max_files_hashed,
        max_bytes_hashed=settings.pdi_mirror_max_bytes_hashed,
        max_seconds=float(settings.pdi_mirror_max_seconds),
        max_file_bytes=settings.pdi_mirror_max_file_bytes,
        settle_seconds=settings.pdi_mirror_settle_seconds,
        root_priority=root_priority(settings),
    )


def root_priority(settings: Settings) -> tuple[str, ...]:
    """WP-NIX-4: `MY_PA_PDI_ROOT_PRIORITY`, the drive ids in the owner's order."""
    return tuple(part.strip() for part in settings.pdi_root_priority.split(",") if part.strip())


def project_document_mirrors(
    settings: Settings,
    engine: Engine,
    *,
    clock: Callable[[], datetime] = utc_now,
    eager: bool = False,
) -> ProjectDocumentMirrors:
    """The mirror service over the configured workspaces, bounded by settings."""
    return ProjectDocumentMirrors(
        stores=ingest_workspace_stores(settings, engine, eager=eager),
        sessions=mirror_sessions(engine),
        settings=mirror_settings(settings),
        clock=clock,
        lock=lambda: single_flight(engine, key=PDI_MIRROR_LOCK_KEY),
    )


def _print(document: Mapping[str, object]) -> None:
    print(json.dumps(document, sort_keys=True, default=str), flush=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="project_document_mirror", description=(__doc__ or "").split("\n")[0]
    )
    commands = parser.add_subparsers(dest="command", required=True)
    register = commands.add_parser("register", help="register one library mirror root")
    register.add_argument("--project-id", required=True)
    register.add_argument("--drive-id", required=True)
    register.add_argument("--side", required=True, choices=["Team", "Shared", "Precon"])
    register.add_argument("--workspace", default="work")
    register.add_argument("--mirror-root", required=True)
    register.add_argument("--library-subroot", required=True)
    register.add_argument("--receipt-dir", required=True)
    register.add_argument("--source-prefix", default="")
    register.add_argument("--exclude", action="append", default=None)
    register.add_argument("--expected-database", required=True)
    native = commands.add_parser("register-native", help="register one native corpus root")
    native.add_argument("--project-id", required=True)
    native.add_argument("--root", required=True)
    native.add_argument("--name", required=True)
    native.add_argument("--workspace", default="mcp")
    native.add_argument("--exclude", action="append", default=None)
    native.add_argument("--expected-database", required=True)
    for name in ("enable", "disable"):
        command = commands.add_parser(name, help=f"{name} one root")
        command.add_argument("--project-id", required=True)
        command.add_argument("--drive-id", required=True)
        command.add_argument("--expected-database", required=True)
    listing = commands.add_parser("list", help="roots and their last pass state")
    listing.add_argument("--project-id")
    run = commands.add_parser("reconcile", help="one pass now, or a dry run")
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
    except MirrorRefusedError as refusal:
        _print({"refused": refusal.code})
        return 1
    except Exception:
        # Never a traceback: a driver error can quote a value. One closed code instead.
        _print({"refused": "run_failed"})
        return 1
    finally:
        engine.dispose()


def _command(args: argparse.Namespace, settings: Settings, engine: Engine, principal: str) -> int:
    service = project_document_mirrors(settings, engine)
    if args.command == "register":
        record = service.register(
            principal,
            args.project_id,
            drive_id=args.drive_id,
            library_side=args.side,
            workspace_id=args.workspace,
            mirror_root=args.mirror_root,
            library_subroot=args.library_subroot,
            receipt_dir=args.receipt_dir,
            source_prefix=args.source_prefix,
            exclusions=tuple(args.exclude) if args.exclude else DEFAULT_EXCLUSIONS,
        )
        _print(
            {
                "registered": record.project_id,
                "drive_id": record.drive_id,
                "library_side": record.library_side,
                "enabled": record.enabled,
                "policy_version": record.policy_version,
            }
        )
        return 0
    if args.command == "register-native":
        record = service.register_native(
            principal,
            args.project_id,
            workspace_id=args.workspace,
            root_path=args.root,
            name=args.name,
            exclusions=tuple(args.exclude) if args.exclude else DEFAULT_EXCLUSIONS,
        )
        _print(
            {
                "registered": record.project_id,
                "drive_id": record.drive_id,
                "root_kind": record.kind.value,
                "enabled": record.enabled,
                "policy_version": record.policy_version,
            }
        )
        return 0
    if args.command in ("enable", "disable"):
        service.set_enabled(
            principal, args.project_id, args.drive_id, enabled=args.command == "enable"
        )
        _print({args.command + "d": args.drive_id, "project_id": args.project_id})
        return 0
    if args.command == "list":
        roots = []
        for root, state in service.list_roots(principal, args.project_id):
            roots.append(
                {
                    "project_id": root.project_id,
                    "drive_id": root.drive_id,
                    "library_side": root.library_side,
                    "root_kind": root.kind.value,
                    "enabled": root.enabled,
                    "policy_version": root.policy_version,
                    "receipt_state": state.receipt_state,
                    "receipt_code": state.receipt_code,
                    "observation_complete": state.enumeration_complete,
                    "counts": dict(sorted(state.counts.items())),
                    "failure_code": state.failure_code,
                }
            )
        _print({"roots": roots})
        return 0
    if args.dry_run:
        report = service.run(principal, dry_run=True)
        _print(
            {"dry_run": True, "counts": dict(sorted(report.counts.items())), "roots": report.roots}
        )
        return 0
    with single_flight(engine, key=PDI_MIRROR_LOCK_KEY) as held:
        if not held:
            _print({"refused": "lock_held"})
            return 1
        report = service.run(principal)
    _print({"counts": dict(sorted(report.counts.items())), "roots": report.roots})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

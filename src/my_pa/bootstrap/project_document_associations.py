"""WP-PDI-14: the project association operator CLI.

```text
PYTHONPATH=src python -m my_pa.bootstrap.project_document_associations status --project-id PRJ
PYTHONPATH=src python -m my_pa.bootstrap.project_document_associations list --project-id PRJ
PYTHONPATH=src python -m my_pa.bootstrap.project_document_associations history \\
    --project-id PRJ --drive-id D [--item-id I]
PYTHONPATH=src python -m my_pa.bootstrap.project_document_associations propose \\
    --project-id PRJ (--dry-run | --expected-database NAME)
PYTHONPATH=src python -m my_pa.bootstrap.project_document_associations decide \\
    --project-id PRJ --scope item|version|path_rule --drive-id D [--item-id I] \\
    [--source-etag E] [--path-prefix P] --class CLASS --authority AUTH [--qualifier CODE] \\
    [--other-project PRJ2:CLASS:AUTH ...] [--basis KIND:VALUE ...] \\
    --decided-by owner|operator|rule --actor ACTOR (--dry-run | --expected-database NAME)
PYTHONPATH=src python -m my_pa.bootstrap.project_document_associations revoke \\
    --project-id PRJ --scope ... --drive-id D [--item-id I] [--source-etag E] \\
    [--path-prefix P] --decided-by owner|operator|rule --actor ACTOR [--note TEXT] \\
    (--dry-run | --expected-database NAME)
PYTHONPATH=src python -m my_pa.bootstrap.project_document_associations import \\
    --file DECISIONS.json (--dry-run | --expected-database NAME)
```

An operator command, not a capability: no MCP client can reach it. The
Principal is the local operator (`local_principal`).

* `status`: the PLAT-18 association counts of one project.
* `list`: the live chain heads (decisions, rules, proposals, revocations).
* `history`: every record of one item (or one drive's path rules), oldest first.
* `propose`: deterministic `unresolved` proposals (never change serving).
* `decide` / `revoke`: one decision, or the revocation of one slot's decision.
* `import`: a decisions file (`pdi-association-decisions-v1`), validated whole
  and applied in one transaction; identical decisions are `unchanged`, so it is
  idempotent. Run it with `--dry-run` first.

Every command that writes refuses `target_mismatch` unless `--expected-database`
names the configured database; `--dry-run` writes nothing. Exit `0` done, `1`
refused, `2` usage. A refusal prints one closed code: no traceback and no
database error text. No model is called.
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

from my_pa.application.project_document_associations import AssociationService, decision_from
from my_pa.bootstrap.gateway import local_principal
from my_pa.bootstrap.settings import load_settings
from my_pa.contracts.ports import ProjectDocumentAssociationRepository
from my_pa.domain.common.time import utc_now
from my_pa.domain.project_documents.association import (
    AssociationClass,
    AssociationError,
    Authority,
    BasisRef,
    DecidedBy,
    OtherProject,
    Scope,
    Target,
)
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.persistence.project_document_association_store import (
    SqlProjectDocumentAssociations,
)

__all__ = ["association_service", "main"]

#: The largest decisions file read.
MAX_IMPORT_BYTES: Final = 8 * 1024 * 1024


def _sessions(
    engine: Engine,
) -> Callable[[], AbstractContextManager[ProjectDocumentAssociationRepository]]:
    @contextmanager
    def session() -> Iterator[ProjectDocumentAssociationRepository]:
        with engine.begin() as connection:
            yield SqlProjectDocumentAssociations(connection)

    return session


def association_service(
    engine: Engine, *, clock: Callable[[], datetime] = utc_now
) -> AssociationService:
    """The association service over `engine`."""
    return AssociationService(_sessions(engine), clock=clock)


def _print(document: Mapping[str, object]) -> None:
    print(json.dumps(document, sort_keys=True, default=str), flush=True)


def _write_mode(parser: argparse.ArgumentParser) -> None:
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--expected-database")


def _target(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--scope", required=True, choices=[scope.value for scope in Scope])
    parser.add_argument("--drive-id", required=True)
    parser.add_argument("--item-id")
    parser.add_argument("--source-etag")
    parser.add_argument("--path-prefix")
    parser.add_argument(
        "--decided-by",
        required=True,
        choices=[d.value for d in DecidedBy if d is not DecidedBy.PROPOSAL],
    )
    parser.add_argument("--actor", required=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="project_document_associations", description=(__doc__ or "").split("\n")[0]
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("status", "list"):
        command = commands.add_parser(name)
        command.add_argument("--project-id", required=True)
    history = commands.add_parser("history")
    history.add_argument("--project-id", required=True)
    history.add_argument("--drive-id", required=True)
    history.add_argument("--item-id")
    propose = commands.add_parser("propose")
    propose.add_argument("--project-id", required=True)
    propose.add_argument("--max-items", type=int, default=5000)
    _write_mode(propose)
    decide = commands.add_parser("decide")
    _target(decide)
    decide.add_argument(
        "--class", dest="klass", required=True, choices=[c.value for c in AssociationClass]
    )
    decide.add_argument("--authority", required=True, choices=[a.value for a in Authority])
    decide.add_argument("--qualifier")
    decide.add_argument("--other-project", action="append", default=[])
    decide.add_argument("--basis", action="append", default=[])
    _write_mode(decide)
    revoke = commands.add_parser("revoke")
    _target(revoke)
    revoke.add_argument("--note")
    _write_mode(revoke)
    imported = commands.add_parser("import")
    imported.add_argument("--file", required=True, type=Path)
    _write_mode(imported)
    return parser


def _other(value: str) -> OtherProject:
    parts = value.split(":")
    if len(parts) != 3:
        raise AssociationError("other_project")
    try:
        return OtherProject(parts[0], AssociationClass(parts[1]), Authority(parts[2]))
    except ValueError:
        raise AssociationError("other_project") from None


def _basis(value: str) -> BasisRef:
    kind, _, text = value.partition(":")
    if not text:
        raise AssociationError("basis")
    return BasisRef(kind, text)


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
        _print(_command(args, association_service(engine), principal))
        return 0
    except AssociationError as error:
        _print({"refused": error.code})
        return 1
    except Exception:
        # Never a traceback: a driver error can quote a value. One closed code.
        _print({"refused": "run_failed"})
        return 1
    finally:
        engine.dispose()


def _command(
    args: argparse.Namespace, service: AssociationService, principal: str
) -> Mapping[str, object]:
    command = args.command
    if command == "status":
        return service.status(principal, args.project_id)
    if command == "list":
        return {"records": service.listing(principal, args.project_id)}
    if command == "history":
        return {"records": service.history(principal, args.project_id, args.drive_id, args.item_id)}
    dry_run = bool(getattr(args, "dry_run", False))
    if command == "propose":
        return service.propose(
            principal, args.project_id, dry_run=dry_run, max_items=args.max_items
        ).document()
    if command == "import":
        data = args.file.read_bytes()
        if len(data) > MAX_IMPORT_BYTES:
            raise AssociationError("file_too_large")
        return service.import_file(principal, data, dry_run=dry_run).document()
    decided_by = DecidedBy(args.decided_by)
    if command == "revoke":
        return service.revoke(
            principal,
            args.project_id,
            decided_by=decided_by,
            target=Target(
                Scope(args.scope), args.drive_id, args.item_id, args.source_etag, args.path_prefix
            ),
            actor_id=args.actor,
            note=args.note,
            dry_run=dry_run,
        ).document()
    decision = decision_from(
        scope=Scope(args.scope),
        drive_id=args.drive_id,
        item_id=args.item_id,
        source_etag=args.source_etag,
        path_prefix=args.path_prefix,
        association_class=AssociationClass(args.klass),
        authority=Authority(args.authority),
        decided_by=decided_by,
        actor_id=args.actor,
        qualifier=args.qualifier,
        other_projects=[_other(value) for value in args.other_project],
        basis=[_basis(value) for value in args.basis],
    )
    return service.apply(principal, args.project_id, [decision], dry_run=dry_run).document()


if __name__ == "__main__":
    raise SystemExit(main())

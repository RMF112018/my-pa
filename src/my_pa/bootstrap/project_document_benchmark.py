"""WP-PDI-7: the representative business benchmark, run by the operator (PDI-PLAT §13.1).

```text
PYTHONPATH=src python -m my_pa.bootstrap.project_document_benchmark \\
    --expectations FILE --project-id PRJ --expected-database NAME
```

An operator command, not a capability: no MCP client can reach it. It reads
the frozen expectations file (`domain.project_documents.benchmark`, written
and verified by the owner from the corpus, never from an answer), runs every
case through the guarded reads as the local operator, in one transaction per
case that the database itself enforces read-only (`postgresql_readonly`, so
any write fails) and that is rolled back, and prints one JSON report: ids, closed codes, counts
and timings only, never a passage or a path.

It never writes, never enables anything and never calls a model: semantic
and hybrid cases answer their labelled lexical fallback here (the semantic
path is measured live through the MCP `project_documents.content_search` and
`context.prepare` surfaces with the switch on; runbook section 14). Refuses
`target_mismatch` unless `--expected-database` names the configured
database, and `expectations_invalid:<code>` for a file outside the format.
Exit `0` done, `1` refused, `2` usage. No traceback, no database error text.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from sqlalchemy import Engine

from my_pa.application.errors import ApplicationError
from my_pa.application.project_document_benchmark import OpenReads, run_benchmark
from my_pa.application.project_document_reads import ProjectDocumentReads
from my_pa.bootstrap.gateway import local_principal
from my_pa.bootstrap.settings import load_settings
from my_pa.domain.common.time import utc_now
from my_pa.domain.project_documents.benchmark import BenchmarkFormatError, load_expectations
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.persistence.project_document_mirror import SqlProjectDocumentMirror
from my_pa.infrastructure.persistence.project_document_relations import (
    SqlProjectDocumentRelations,
)

__all__ = ["main", "read_only_reads"]

#: The largest expectations file read (a frozen corpus of at most 500 cases).
MAX_EXPECTATIONS_BYTES = 4 * 1024 * 1024


def read_only_reads(engine: Engine, *, principal_id: str, now: datetime) -> OpenReads:
    """Per case: a database-enforced READ ONLY transaction, always rolled back."""
    readonly = engine.execution_options(postgresql_readonly=True)

    @contextmanager
    def open_reads() -> Iterator[ProjectDocumentReads]:
        with readonly.connect() as connection:
            transaction = connection.begin()
            repository = SqlProjectDocumentRelations(connection)
            try:
                yield ProjectDocumentReads(
                    repository,
                    principal_id=principal_id,
                    grants=None,
                    now=now,
                    mirror=SqlProjectDocumentMirror(connection),
                    relations=repository,
                )
            finally:
                transaction.rollback()

    return open_reads


def _print(document: object) -> None:
    print(json.dumps(document, sort_keys=True, default=str), flush=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="project_document_benchmark", description=(__doc__ or "").split("\n")[0]
    )
    parser.add_argument("--expectations", required=True)
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--expected-database", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    settings = load_settings()
    if settings.parsed_database_url().database != args.expected_database:
        _print({"refused": "target_mismatch"})
        return 1
    path = Path(args.expectations)
    try:
        if path.stat().st_size > MAX_EXPECTATIONS_BYTES:
            _print({"refused": "expectations_invalid:too_large"})
            return 1
        expectations = load_expectations(path.read_bytes())
    except BenchmarkFormatError as refused:
        _print({"refused": f"expectations_invalid:{refused.code}"})
        return 1
    except OSError:
        _print({"refused": "expectations_unreadable"})
        return 1
    principal = local_principal().principal_id
    engine = create_database_engine(settings.parsed_database_url(), statement_timeout_ms=120_000)

    open_reads = read_only_reads(engine, principal_id=principal, now=utc_now())
    try:
        report = run_benchmark(expectations, open_reads=open_reads, project_id=args.project_id)
    except ApplicationError as refused:
        _print({"refused": refused.code.value})
        return 1
    except Exception:
        # Never a traceback: a driver error can quote a value. One closed code instead.
        _print({"refused": "run_failed"})
        return 1
    finally:
        engine.dispose()
    _print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

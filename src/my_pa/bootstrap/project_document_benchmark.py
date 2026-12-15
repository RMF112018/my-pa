"""WP-PDI-7 / WP-PDI-15: the representative business benchmark, operator-run (PDI-PLAT §13.1).

```text
PYTHONPATH=src python -m my_pa.bootstrap.project_document_benchmark \\
    --expectations FILE --project-id PRJ --expected-database NAME \\
    [--parent-key FILE] [--owner-evidence FILE ...] [--report v1|v2|v2.1] \\
    [--commit SHA --receipt FILE]
PYTHONPATH=src python -m my_pa.bootstrap.project_document_benchmark \\
    --compare A.json B.json [--baseline-key FILE --baseline-sha256 HEX] [--out FILE]
PYTHONPATH=src python -m my_pa.bootstrap.project_document_benchmark \\
    --freeze KEY --out FILE --project-id PRJ --expected-database NAME
```

An operator command, not a capability: no MCP client can reach it. It reads
the frozen expectations file (`pdi-benchmark-expectations-v1` or `-v2`,
written and verified by the owner from the corpus, never from an answer), runs
every case through the guarded reads as the local operator, in one
transaction per case that the database itself enforces read-only
(`postgresql_readonly`, so any write fails) and that is rolled back, and
prints one JSON report: ids, closed codes, counts and timings only, never a
passage or a path. A v1 key answers the unchanged `pdi-benchmark-report-v1`
(or, with `--report v2`, a v2 report); a v2 key answers
`pdi-benchmark-report-v2`. An amending v2 key needs `--parent-key` (the exact
parent file) and is refused with `amendment_invalid:<code>` unless it chains
honestly (`domain.project_documents.benchmark_v2`).

It never writes and never enables anything. A semantic or hybrid run embeds
its query with the configured local model only when `MY_PA_LOCAL_MODEL_ENABLED`
and `MY_PA_PDI_SEMANTIC_ENABLED` are both on; otherwise it answers its labelled
lexical fallback (`fallback: true` on the run).

`--compare` reads two reports and prints the comparison
(`domain.project_documents.benchmark_compare`); it opens no database.
`--baseline-key` names the key report A was run with: its SHA-256 must be A's
recorded key hash (a v2 A) and the key B amends, or B's own key only when B is
an unamended v1 key, else `baseline_key_mismatch`. A report A that records no
key hash (v1) needs `--baseline-key` with `--baseline-sha256`, the published
SHA-256 of that key (`baseline_required`, `baseline_sha256_mismatch`), and
is cross-checked case by case against the key. `--owner-evidence FILE`
(repeatable) supplies the evidence each `owner_reclassified` decision names: the
file's base name must be the base name of `owner_decision.path` and its SHA-256
`owner_decision.sha256` (`amendment_invalid:amendment_owner_evidence_unverified`).
`--freeze` reads the project's served publications and writes a copy of the
key with `corpus.frozen_at` and `corpus.publications` set and nothing else
changed; it refuses an existing `--out`.

WP-PDI-17: a `pdi-benchmark-expectations-v2.1` key answers
`pdi-benchmark-report-v2.1` and needs `--commit` (the executable's commit, 7 to
40 lower-case hex: `commit_required`, `commit_invalid`) and `--receipt FILE`
(`receipt_required`): the validator transcript of the key and its amendment
link (`benchmark_v21.validation_receipt`), written before any read, refused or
not, and hashed into the report. The run pins the corpus at its start and
re-reads the pins after every observation (`corpus_pins`); on any drift it
stops and prints the partial, unqualified report with `"aborted":
"corpus_drift"` (exit `1`). Beside the typed `--commit`, the receipt and the
run record carry the running build's commit (`build_commit`: the
`MY_PA_BUILD_COMMIT` environment value, else `git rev-parse HEAD` of this
checkout, else unavailable) and `commit_check` (`match`, `mismatch`,
`unavailable`); a mismatch is recorded, never refused.

Refusals are one closed code: `target_mismatch`, `expectations_invalid:<code>`,
`expectations_unreadable`, `amendment_invalid:<code>`, `report_invalid`,
`baseline_key_mismatch`, `baseline_required`, `baseline_sha256_mismatch`,
`owner_evidence_unreadable`, `output_exists`, `publication_missing`,
`report_schema_unsupported`, `commit_required`, `commit_invalid`,
`receipt_required`, `receipt_exists`. Exit `0` done, `1` refused, `2` usage. No
traceback, no database error text.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Final

from sqlalchemy import Engine

from my_pa.application.errors import ApplicationError
from my_pa.application.project_document_benchmark import (
    OpenReads,
    QuerySemantics,
    corpus_pins,
    run_benchmark,
    run_benchmark_v2,
    run_benchmark_v21,
    served_publications,
)
from my_pa.application.project_document_reads import PassageSemantics, ProjectDocumentReads
from my_pa.bootstrap.gateway import local_principal
from my_pa.bootstrap.local_model import local_model
from my_pa.bootstrap.settings import Settings, load_settings
from my_pa.contracts.local_model import EmbedRequest, LocalModelError, LocalModelPort
from my_pa.domain.common.time import utc_now
from my_pa.domain.project_documents.benchmark import EXPECTATIONS_SCHEMA, BenchmarkFormatError
from my_pa.domain.project_documents.benchmark_compare import ComparisonError, compare_reports
from my_pa.domain.project_documents.benchmark_v2 import (
    EXPECTATIONS_SCHEMA_V21,
    REPORT_SCHEMA_V1,
    REPORT_SCHEMA_V2,
    AmendmentError,
    Key,
    freeze,
    load_key,
    sha256_of,
    validate_amendment,
)
from my_pa.domain.project_documents.benchmark_v21 import (
    REPORT_SCHEMA_V21,
    PinSource,
    receipt_bytes,
    validation_receipt,
)
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.persistence.project_document_mirror import SqlProjectDocumentMirror
from my_pa.infrastructure.persistence.project_document_relations import (
    SqlProjectDocumentRelations,
)

__all__ = ["main", "read_only_pins", "read_only_reads"]

#: The largest expectations file read (a frozen corpus of at most 500 cases).
MAX_EXPECTATIONS_BYTES = 4 * 1024 * 1024


def read_only_reads(engine: Engine, *, principal_id: str, now: datetime) -> OpenReads:
    """Per case: a database-enforced READ ONLY transaction, always rolled back."""
    readonly = engine.execution_options(postgresql_readonly=True)

    @contextmanager
    def open_reads(semantic: PassageSemantics | None = None) -> Iterator[ProjectDocumentReads]:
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
                    semantic=semantic,
                )
            finally:
                transaction.rollback()

    return open_reads


def read_only_pins(
    engine: Engine, *, principal_id: str, project_id: str, semantic_model: str | None
) -> PinSource:
    """WP-PDI-17: one database-enforced READ ONLY read of every pin, rolled back."""
    readonly = engine.execution_options(postgresql_readonly=True)

    def pins() -> dict[str, str | None]:
        with readonly.connect() as connection:
            transaction = connection.begin()
            try:
                return corpus_pins(
                    SqlProjectDocumentRelations(connection),
                    principal_id=principal_id,
                    project_id=project_id,
                    semantic_model=semantic_model,
                )
            finally:
                transaction.rollback()

    return pins


_COMMIT: Final = re.compile(r"\A[0-9a-f]{7,40}\Z")


def _print(document: object) -> None:
    print(json.dumps(document, sort_keys=True, default=str), flush=True)


class _RefusedError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="project_document_benchmark", description=(__doc__ or "").split("\n")[0]
    )
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--expectations")
    action.add_argument("--compare", nargs=2, metavar=("A", "B"))
    action.add_argument("--freeze", metavar="KEY")
    parser.add_argument("--project-id")
    parser.add_argument("--expected-database")
    parser.add_argument("--parent-key")
    parser.add_argument("--report", choices=("v1", "v2", "v2.1"))
    parser.add_argument("--commit")
    parser.add_argument("--receipt")
    parser.add_argument("--baseline-key")
    parser.add_argument("--baseline-sha256")
    parser.add_argument("--owner-evidence", action="append", default=[])
    parser.add_argument("--out")
    return parser


def _read(path: str, *, refusal: str = "expectations_unreadable") -> bytes:
    file = Path(path)
    try:
        if file.stat().st_size > MAX_EXPECTATIONS_BYTES:
            raise _RefusedError("expectations_invalid:too_large")
        return file.read_bytes()
    except OSError:
        raise _RefusedError(refusal) from None


def _key(path: str) -> tuple[bytes, Key]:
    data = _read(path)
    try:
        return data, load_key(data)
    except AmendmentError as refused:
        raise _RefusedError(f"amendment_invalid:{refused.code}") from None
    except BenchmarkFormatError as refused:
        raise _RefusedError(f"expectations_invalid:{refused.code}") from None


def _write(path: str, data: bytes) -> None:
    try:
        with Path(path).open("xb") as out:
            out.write(data)
    except FileExistsError:
        raise _RefusedError("output_exists") from None
    except OSError:
        raise _RefusedError("output_unwritable") from None


def _records_key(report: object) -> bool:
    """False for a report that records no key hash; a malformed one is left to the
    comparison (`report_invalid`)."""
    if not isinstance(report, dict) or report.get("schema") not in (
        REPORT_SCHEMA_V1,
        REPORT_SCHEMA_V2,
    ):
        return True
    identity = report.get("expectations")
    return isinstance(identity, dict) and isinstance(identity.get("sha256"), str)


def _baseline(args: argparse.Namespace, report_a: object) -> Key | None:
    """The key report A was run with, checked against its published SHA-256.

    A report that records no key hash (a v1 report) needs both `--baseline-key`
    and `--baseline-sha256` (`baseline_required`); the file's SHA-256 must be the
    published one (`baseline_sha256_mismatch`).
    """
    given = args.baseline_key is not None, args.baseline_sha256 is not None
    if given[1] and not given[0]:
        raise _RefusedError("baseline_required")
    if not _records_key(report_a) and not all(given):
        raise _RefusedError("baseline_required")
    if args.baseline_key is None:
        return None
    key = _key(args.baseline_key)[1]
    if args.baseline_sha256 is not None and args.baseline_sha256 != key.sha256:
        raise _RefusedError("baseline_sha256_mismatch")
    return key


def _compare(args: argparse.Namespace) -> dict[str, object]:
    a_path, b_path = args.compare
    reports = []
    for path in (a_path, b_path):
        data = _read(path, refusal="report_unreadable")
        try:
            reports.append((data, json.loads(data.decode("utf-8"))))
        except (UnicodeDecodeError, ValueError):
            raise _RefusedError("report_invalid") from None
    baseline = _baseline(args, reports[0][1])
    try:
        comparison = compare_reports(
            reports[0][1],
            reports[1][1],
            a_sha256=sha256_of(reports[0][0]),
            b_sha256=sha256_of(reports[1][0]),
            baseline_key=baseline,
        )
    except ComparisonError as refused:
        raise _RefusedError(refused.code) from None
    if args.out is not None:
        _write(args.out, (json.dumps(comparison, sort_keys=True, indent=2) + "\n").encode())
    return comparison


def _semantics(settings: Settings, key: Key) -> QuerySemantics | None:
    """The configured local model, only when a run asks for it and both switches are on."""
    wanted = any(mode != "lexical" for case in key.cases for mode in case.modes)
    if not (wanted and settings.local_model_enabled and settings.pdi_semantic_enabled):
        return None
    model = local_model(settings, for_queries=True)
    return QuerySemantics(
        model=settings.local_model_embed_model, embed=lambda query: _embed(model, query)
    )


def _embed(model: LocalModelPort, query: str) -> tuple[float, ...] | None:
    """The query's vector, or `None` (asleep, failing or empty): the run then falls back.

    Embeds directly (as the indexers do); it never scores the vector index itself.
    """
    if not model.available(fresh=True):
        return None
    try:
        result = model.embed(EmbedRequest(texts=(query,), purpose="search"))
    except LocalModelError:
        return None
    if len(result.vectors) != 1 or not result.vectors[0]:
        return None
    return result.vectors[0]


def _database(args: argparse.Namespace, parser: argparse.ArgumentParser) -> Settings:
    if args.project_id is None or args.expected_database is None:
        parser.error("--project-id and --expected-database are required")
    settings = load_settings()
    if settings.parsed_database_url().database != args.expected_database:
        raise _RefusedError("target_mismatch")
    return settings


def _run(args: argparse.Namespace, parser: argparse.ArgumentParser) -> dict[str, object] | None:
    if args.compare is not None:
        return _compare(args)
    if args.freeze is not None:
        if args.out is None:
            parser.error("--freeze needs --out")
        settings = _database(args, parser)
        data = _key(args.freeze)[0]
        if Path(args.out).exists():
            raise _RefusedError("output_exists")
        served = _with_reads(
            settings, lambda open_reads: served_publications(open_reads, args.project_id)
        )
        try:
            frozen = freeze(data, served, utc_now().strftime("%Y-%m-%dT%H:%M:%SZ"))
        except BenchmarkFormatError as refused:
            raise _RefusedError(refused.code) from None
        _write(args.out, frozen)
        return {"frozen": args.out, "publications": served, "sha256": sha256_of(frozen)}
    settings = _database(args, parser)
    data, key = _key(args.expectations)
    parent = None if args.parent_key is None else _read(args.parent_key)
    evidence = [
        (Path(path).name, sha256_of(_read(path, refusal="owner_evidence_unreadable")))
        for path in args.owner_evidence
    ]
    if key.schema == EXPECTATIONS_SCHEMA_V21 or args.report == "v2.1":
        return _run_v21(args, settings, data, key, parent, evidence)
    try:
        denominator = validate_amendment(key, parent, evidence)
    except AmendmentError as refused:
        raise _RefusedError(f"amendment_invalid:{refused.code}") from None
    report = args.report or ("v1" if key.schema == EXPECTATIONS_SCHEMA else "v2")
    if report == "v1" and key.schema != EXPECTATIONS_SCHEMA:
        raise _RefusedError("report_schema_unsupported")
    if report == "v1":
        return _with_reads(
            settings,
            lambda open_reads: run_benchmark(
                key.expectations, open_reads=open_reads, project_id=args.project_id
            ),
        )
    semantics = _semantics(settings, key)
    return _with_reads(
        settings,
        lambda open_reads: run_benchmark_v2(
            key,
            open_reads=open_reads,
            project_id=args.project_id,
            semantics=semantics,
            denominator=denominator,
            owner_evidence=evidence,
        ),
    )


def _run_v21(
    args: argparse.Namespace,
    settings: Settings,
    data: bytes,
    key: Key,
    parent: bytes | None,
    evidence: list[tuple[str, str]],
) -> dict[str, object]:
    """WP-PDI-17: validate with a transcript, then run pinned (module docstring)."""
    if key.schema != EXPECTATIONS_SCHEMA_V21 or args.report not in (None, "v2.1"):
        raise _RefusedError("report_schema_unsupported")
    if args.commit is None:
        raise _RefusedError("commit_required")
    if not _COMMIT.match(args.commit):
        raise _RefusedError("commit_invalid")
    if args.receipt is None:
        raise _RefusedError("receipt_required")
    build = build_commit()
    receipt, checked, denominator = validation_receipt(
        data,
        key_name=args.expectations,
        parent=None if parent is None else (args.parent_key, parent),
        owner_evidence=evidence,
        commit=args.commit,
        build=build,
    )
    written = receipt_bytes(receipt)
    try:
        _write(args.receipt, written)
    except _RefusedError as refused:
        raise _RefusedError(
            "receipt_exists" if refused.code == "output_exists" else refused.code
        ) from None
    refusal = receipt["refusal"]
    if checked is None or denominator is None:
        raise _RefusedError(str(refusal))
    semantics = _semantics(settings, checked)

    def work(engine: Engine, principal: str) -> dict[str, object]:
        return run_benchmark_v21(
            checked,
            open_reads=read_only_reads(engine, principal_id=principal, now=utc_now()),
            project_id=args.project_id,
            pins=read_only_pins(
                engine,
                principal_id=principal,
                project_id=args.project_id,
                semantic_model=None if semantics is None else semantics.model,
            ),
            commit=args.commit,
            receipt_sha256=sha256_of(written),
            now=utc_now,
            semantics=semantics,
            denominator=denominator,
            owner_evidence=evidence,
            build=build,
        )

    report = _with_engine(settings, work)
    assert report["schema"] == REPORT_SCHEMA_V21  # noqa: S101 - run_benchmark_v21 sets it
    return report


#: The running build's commit, when the image or the environment states it.
BUILD_COMMIT_ENV: Final = "MY_PA_BUILD_COMMIT"


def build_commit(
    environ: Mapping[str, str] = os.environ, checkout: Path | None = None
) -> tuple[str | None, str]:
    """`(commit, source)` of the code running this CLI, to set beside `--commit`.

    `MY_PA_BUILD_COMMIT` (set from the image's revision label at build or deploy) wins;
    else `git rev-parse HEAD` of the checkout this module runs from; else
    `(None, "unavailable")`, recorded, never refused.
    """
    stated = environ.get(BUILD_COMMIT_ENV, "").strip().lower()
    if _COMMIT.match(stated):
        return stated, "env"
    root = checkout if checkout is not None else Path(__file__).resolve().parents[3]
    git = shutil.which("git")
    if git is None or not (root / ".git").exists():
        return None, "unavailable"
    try:
        found = subprocess.run(  # noqa: S603 - a fixed argv, no shell
            [git, "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None, "unavailable"
    head = found.stdout.strip().lower()
    return (head, "git") if found.returncode == 0 and _COMMIT.match(head) else (None, "unavailable")


def _with_reads[T](settings: Settings, work: Callable[[OpenReads], T]) -> T:
    return _with_engine(
        settings,
        lambda engine, principal: work(
            read_only_reads(engine, principal_id=principal, now=utc_now())
        ),
    )


def _with_engine[T](settings: Settings, work: Callable[[Engine, str], T]) -> T:
    principal = local_principal().principal_id
    engine = create_database_engine(settings.parsed_database_url(), statement_timeout_ms=120_000)
    try:
        return work(engine, principal)
    except ApplicationError as refused:
        raise _RefusedError(refused.code.value) from None
    except _RefusedError:
        raise
    except Exception:
        # Never a traceback: a driver error can quote a value. One closed code instead.
        raise _RefusedError("run_failed") from None
    finally:
        engine.dispose()


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        document = _run(args, parser)
    except _RefusedError as refused:
        _print({"refused": refused.code})
        return 1
    _print(document)
    return 1 if isinstance(document, dict) and document.get("aborted") else 0


if __name__ == "__main__":
    raise SystemExit(main())

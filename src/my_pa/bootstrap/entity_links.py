"""WP-ELR-1/1b: the entity link composition and its operator CLI.

```text
PYTHONPATH=src python -m my_pa.bootstrap.entity_links run
PYTHONPATH=src python -m my_pa.bootstrap.entity_links coverage [--sample N]
PYTHONPATH=src python -m my_pa.bootstrap.entity_links mentions-sample --kind K [--limit N]
```

An operator command, not a capability: no MCP client can reach it. The cycles
plane composes the same `EntityLinkPass` (`apps/worker.py`).

* `run` is one link pass now, under the step's lock (`lock_held` while the cycle
  step holds it), with the configured budget; it prints the pass's counts. It
  does not need `MY_PA_ENTITY_LINKS_ENABLED` (an operator may backfill with the
  step off) and never needs the local model.
* `coverage` prints one line per linked source kind: indexed sources, sources
  with at least one link, distinct entities linked, the linked share, and per role
  its links and distinct entities. Then, unless `--sample 0`, one `dry_run` line
  per kind: the kind's newest `--sample` (default 200) indexed sources resolved
  *read-only* under the current rules and directory (nothing is written), with
  their outcome counts and the ten most frequent unlinked outcomes (`ambiguous`,
  `unresolved_party`, `unresolved_speaker`, `no_match`), each named only by a
  12-hex SHA-256 prefix of its normalized key. Counts only.
* `mentions-sample --kind K --limit N` prints, for up to `N` (default 20, at most
  500) sources of a mention kind with stored mention links (spread by a hash of
  their id), one line each: the SHA-256 prefix of the source id, its mention
  count per method and the SHA-256 prefixes of its entity ids; then a totals line.
  For owner-side precision review through a separate path: the owner maps the
  prefixes back on their own machine. No name, no text, no raw id.

A key or id prefix is a pseudonym, not anonymisation: anyone holding the
directory can recompute it. Output stays operator-side.

The Principal is the local operator (`local_principal`). Exit `0` done, `1`
refused, `2` usage. Any failure prints `{"refused": "run_failed"}` only: no
traceback and no database error text (a CHECK's DETAIL can quote a value).
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from datetime import datetime
from typing import Final

from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError

from my_pa.application.entity_links import (
    LOAD_BATCH,
    EntityLinkPass,
    EntityLinkSettings,
    EntityLinkStore,
    coverage_payload,
    outcome_payload,
)
from my_pa.bootstrap.gateway import local_principal
from my_pa.bootstrap.settings import Settings, load_settings
from my_pa.domain.common.time import utc_now
from my_pa.domain.search.entity_links import (
    INDEX_TEXT_KINDS,
    LINKED_KINDS,
    EntityDirectory,
    LinkMethod,
    resolve,
)
from my_pa.domain.search.semantic_sources import SemanticSourceKind
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.jobs.cycle_scheduler import advisory_lock_key, single_flight
from my_pa.infrastructure.persistence.entity_links import SqlEntityLinkStore

__all__ = ["ENTITY_LINKS_LOCK_KEY", "EntityLinkStoreError", "entity_link_pass", "main"]

#: The session advisory-lock key the cycle step and `run` contend for.
ENTITY_LINKS_LOCK_KEY: Final = advisory_lock_key(b"my-pa-entity-links")
#: `coverage --sample` default, and the most `mentions-sample --limit` admits.
DEFAULT_SAMPLE: Final = 200
MAX_MENTION_SAMPLE: Final = 500


class EntityLinkStoreError(Exception):
    """The link store failed. Raised in place of the driver's error, never chained,
    so no server detail (which can quote a value) travels further."""


def entity_link_sessions(engine: Engine) -> Callable[[], AbstractContextManager[EntityLinkStore]]:
    """One transaction per session over the link tables."""

    @contextmanager
    def session() -> Iterator[EntityLinkStore]:
        try:
            with engine.begin() as connection:
                yield SqlEntityLinkStore(connection)
        except SQLAlchemyError:
            raise EntityLinkStoreError("store_failed") from None

    return session


def entity_link_pass(
    settings: Settings, engine: Engine, *, clock: Callable[[], datetime] = utc_now
) -> EntityLinkPass:
    """The link pass, bounded by `MY_PA_ENTITY_LINKS_MAX_SOURCES` and `_MAX_SECONDS`."""
    return EntityLinkPass(
        sessions=entity_link_sessions(engine),
        settings=EntityLinkSettings(
            max_sources=settings.entity_links_max_sources,
            max_seconds=float(settings.entity_links_max_seconds),
            mention_exclude=_excluded(settings.entity_links_mention_exclude),
            crowded_organization_persons=settings.entity_links_crowded_organization_persons,
        ),
        clock=clock,
    )


def _excluded(value: str) -> frozenset[str]:
    return frozenset(item for item in value.split(",") if item)


def _print(document: Mapping[str, object]) -> None:
    print(json.dumps(document, sort_keys=True, default=str), flush=True)


def pseudonym(value: str) -> str:
    """A 12-hex SHA-256 prefix of an id, for counts-only output."""
    return hashlib.sha256(value.encode()).hexdigest()[:12]


def _non_negative(value: str) -> int:
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must be >= 0")
    return number


def _sample_limit(value: str) -> int:
    number = int(value)
    if not 1 <= number <= MAX_MENTION_SAMPLE:
        raise argparse.ArgumentTypeError(f"must be 1..{MAX_MENTION_SAMPLE}")
    return number


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="entity_links", description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="one link pass now")
    coverage = commands.add_parser(
        "coverage", help="per source kind and role: links and entities; a read-only dry run"
    )
    coverage.add_argument("--sample", type=_non_negative, default=DEFAULT_SAMPLE)
    sample = commands.add_parser(
        "mentions-sample", help="hashed ids and counts of stored mention links"
    )
    sample.add_argument(
        "--kind", required=True, choices=sorted(kind.value for kind in INDEX_TEXT_KINDS)
    )
    sample.add_argument("--limit", type=_sample_limit, default=20)
    return parser


@contextmanager
def _read_only(engine: Engine) -> Iterator[SqlEntityLinkStore]:
    """One `READ ONLY` transaction, always rolled back: the CLI's reads write nothing."""
    try:
        with engine.connect() as connection:
            connection.execute(text("SET TRANSACTION READ ONLY"))
            try:
                yield SqlEntityLinkStore(connection)
            finally:
                connection.rollback()
    except SQLAlchemyError:
        raise EntityLinkStoreError("store_failed") from None


def _dry_run(
    store: SqlEntityLinkStore, principal: str, limit: int, exclude: frozenset[str] = frozenset()
) -> list[dict[str, object]]:
    """Each linked kind's newest `limit` sources resolved without writing anything."""
    directory = EntityDirectory.build(store.directory(principal), utc_now(), exclude)
    payloads: list[dict[str, object]] = []
    for kind in LINKED_KINDS:
        sources = store.indexed_sources(principal, kind, limit)
        resolutions = []
        for start in range(0, len(sources), LOAD_BATCH):
            for loaded in store.load_many(principal, sources[start : start + LOAD_BATCH]):
                resolutions.append(resolve(loaded, directory))
        payloads.append(outcome_payload(kind.value, resolutions))
    return payloads


def _mention_sample(
    store: SqlEntityLinkStore, principal: str, kind: SemanticSourceKind, limit: int
) -> list[dict[str, object]]:
    lines: list[dict[str, object]] = []
    totals = {"sources": 0, "mentions": 0}
    for source_id, mentions in store.mention_sample(principal, kind, limit):
        methods = {method.value: 0 for method in (LinkMethod.NAME_EXACT, LinkMethod.ALIAS_EXACT)}
        for _, method in mentions:
            methods[method] = methods.get(method, 0) + 1
        lines.append(
            {
                "source": pseudonym(source_id),
                "mentions": len(mentions),
                "methods": methods,
                "entities": [pseudonym(entity_id) for entity_id, _ in mentions],
            }
        )
        totals["sources"] += 1
        totals["mentions"] += len(mentions)
    lines.append({"source_kind": kind.value, "totals": totals})
    return lines


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    settings = load_settings()
    principal = local_principal().principal_id
    engine = create_database_engine(settings.parsed_database_url(), statement_timeout_ms=30_000)
    try:
        if args.command == "run":
            with single_flight(engine, key=ENTITY_LINKS_LOCK_KEY) as held:
                if not held:
                    _print({"refused": "lock_held"})
                    return 1
                report = entity_link_pass(settings, engine).run(principal)
            _print({"counts": dict(report.counts)})
            return 0
        if args.command == "mentions-sample":
            with _read_only(engine) as reader:
                lines = _mention_sample(
                    reader, principal, SemanticSourceKind(args.kind), args.limit
                )
            for line in lines:
                _print(line)
            return 0
        with _read_only(engine) as reader:
            rows = reader.coverage(principal)
            excluded = _excluded(settings.entity_links_mention_exclude)
            crowd = settings.entity_links_crowded_organization_persons
            if crowd > 0:
                excluded = excluded | reader.crowded_organizations(principal, crowd)
            dry = _dry_run(reader, principal, args.sample, excluded) if args.sample else []
        for row in coverage_payload(rows):
            _print(row)
        if dry:
            for payload in dry:
                _print({"dry_run": payload})
        return 0
    except Exception:
        # Never a traceback: a driver error can quote a value. One closed code instead.
        _print({"refused": "run_failed"})
        return 1
    finally:
        engine.dispose()


if __name__ == "__main__":  # pragma: no cover - the command line
    raise SystemExit(main())

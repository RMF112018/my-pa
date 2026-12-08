"""WP-ELR-1: the entity link composition and its operator CLI.

```text
PYTHONPATH=src python -m my_pa.bootstrap.entity_links run
PYTHONPATH=src python -m my_pa.bootstrap.entity_links coverage
```

An operator command, not a capability: no MCP client can reach it. The cycles
plane composes the same `EntityLinkPass` (`apps/worker.py`).

* `run` is one link pass now, under the step's lock (`lock_held` while the cycle
  step holds it), with the configured budget; it prints the pass's counts. It
  does not need `MY_PA_ENTITY_LINKS_ENABLED` (an operator may backfill with the
  step off) and never needs the local model.
* `coverage` prints one line per linked source kind: indexed sources, sources
  with at least one link, distinct entities linked and the linked share. Counts
  only: no id, no name, no address.

The Principal is the local operator (`local_principal`). Exit `0` done, `1`
refused, `2` usage. Any failure prints `{"refused": "run_failed"}` only: no
traceback and no database error text (a CHECK's DETAIL can quote a value).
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

from my_pa.application.entity_links import (
    EntityLinkPass,
    EntityLinkSettings,
    EntityLinkStore,
    coverage_payload,
)
from my_pa.bootstrap.gateway import local_principal
from my_pa.bootstrap.settings import Settings, load_settings
from my_pa.domain.common.time import utc_now
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.jobs.cycle_scheduler import advisory_lock_key, single_flight
from my_pa.infrastructure.persistence.entity_links import SqlEntityLinkStore

__all__ = ["ENTITY_LINKS_LOCK_KEY", "EntityLinkStoreError", "entity_link_pass", "main"]

#: The session advisory-lock key the cycle step and `run` contend for.
ENTITY_LINKS_LOCK_KEY: Final = advisory_lock_key(b"my-pa-entity-links")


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
        ),
        clock=clock,
    )


def _print(document: Mapping[str, object]) -> None:
    print(json.dumps(document, sort_keys=True, default=str), flush=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="entity_links", description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="one link pass now")
    commands.add_parser("coverage", help="per source kind: sources, linked sources, entities")
    return parser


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
        with entity_link_sessions(engine)() as store:
            rows = store.coverage(principal)
        for row in coverage_payload(rows):
            _print(row)
        return 0
    except Exception:
        # Never a traceback: a driver error can quote a value. One closed code instead.
        _print({"refused": "run_failed"})
        return 1
    finally:
        engine.dispose()


if __name__ == "__main__":  # pragma: no cover - the command line
    raise SystemExit(main())

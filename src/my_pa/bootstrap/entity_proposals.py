"""WP-ELR-3a: the entity proposal composition and its operator CLI.

```text
PYTHONPATH=src python -m my_pa.bootstrap.entity_proposals run
PYTHONPATH=src python -m my_pa.bootstrap.entity_proposals coverage
```

An operator command, not a capability: no MCP client can reach it. The cycles
plane composes the same `EntityProposalPass` (`apps/worker.py`) when
`MY_PA_ENTITY_PROPOSALS_ENABLED` is on.

* `run` is one proposal pass now, under the step's lock (`lock_held` while the
  cycle step holds it), with the configured budget and exclusions; it prints the
  pass's counts. It does not need the switch (an operator may run one pass with
  the step off).
* `coverage` prints, from one read-only transaction that writes nothing: the
  party and attendee row totals (rows, unresolved/current, bound), a dry run of
  the candidate derivation (seen, candidates, ambiguous, no_match, excluded, and
  how many candidates are already raised), and the source-binding proposals per
  kind and state. Counts only: no label, no address, no id.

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

from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError

from my_pa.application.entity_proposals import (
    EntityProposalPass,
    EntityProposalSettings,
    EntityProposalStore,
    candidates_for,
)
from my_pa.bootstrap.gateway import local_principal
from my_pa.bootstrap.settings import Settings, load_settings
from my_pa.domain.common.time import utc_now
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.jobs.cycle_scheduler import advisory_lock_key, single_flight
from my_pa.infrastructure.persistence.entity_proposals import SqlEntityProposalStore

__all__ = [
    "ENTITY_PROPOSALS_LOCK_KEY",
    "EntityProposalStoreError",
    "entity_proposal_pass",
    "main",
]

#: The session advisory-lock key the cycle step and `run` contend for.
ENTITY_PROPOSALS_LOCK_KEY: Final = advisory_lock_key(b"my-pa-entity-proposals")


class EntityProposalStoreError(Exception):
    """The store failed. Raised in place of the driver's error, never chained, so
    no server detail (which can quote a value) travels further."""


def entity_proposal_sessions(
    engine: Engine,
) -> Callable[[], AbstractContextManager[EntityProposalStore]]:
    """One transaction per session over the proposal pass's reads and its one write."""

    @contextmanager
    def session() -> Iterator[EntityProposalStore]:
        try:
            with engine.begin() as connection:
                yield SqlEntityProposalStore(connection)
        except SQLAlchemyError:
            raise EntityProposalStoreError("store_failed") from None

    return session


def entity_proposal_pass(
    settings: Settings, engine: Engine, *, clock: Callable[[], datetime] = utc_now
) -> EntityProposalPass:
    """The pass, bounded by `MY_PA_ENTITY_PROPOSALS_MAX_PER_PASS`."""
    return EntityProposalPass(
        sessions=entity_proposal_sessions(engine),
        settings=EntityProposalSettings(
            max_proposals=settings.entity_proposals_max_per_pass,
            exclude=settings.entity_proposals_exclude_ids,
        ),
        clock=clock,
    )


def _print(document: Mapping[str, object]) -> None:
    print(json.dumps(document, sort_keys=True, default=str), flush=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="entity_proposals", description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="one proposal pass now")
    commands.add_parser("coverage", help="row totals, a read-only dry run, proposals by state")
    return parser


@contextmanager
def _read_only(engine: Engine) -> Iterator[SqlEntityProposalStore]:
    """One `READ ONLY` transaction, always rolled back: `coverage` writes nothing."""
    try:
        with engine.connect() as connection:
            connection.execute(text("SET TRANSACTION READ ONLY"))
            try:
                yield SqlEntityProposalStore(connection)
            finally:
                connection.rollback()
    except SQLAlchemyError:
        raise EntityProposalStoreError("store_failed") from None


def coverage_lines(
    store: SqlEntityProposalStore, principal: str, exclude: frozenset[str], now: datetime
) -> list[dict[str, object]]:
    """The `coverage` lines (module docstring). Counts only."""
    candidates, derived = candidates_for(store, principal, now, exclude)
    raised = store.raised_digests(principal)
    already = sum(1 for candidate in candidates if candidate.digest in raised)
    by_kind: dict[str, int] = {}
    for candidate in candidates:
        by_kind[candidate.kind.value] = by_kind.get(candidate.kind.value, 0) + 1
    return [
        {"rows": dict(sorted(store.row_totals(principal).items()))},
        {
            "dry_run": {
                **{name: int(derived.get(name, 0)) for name in sorted(derived)},
                "candidates_by_kind": dict(sorted(by_kind.items())),
                "already_raised": already,
            }
        },
        {"proposals": store.proposal_states(principal)},
    ]


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    settings = load_settings()
    principal = local_principal().principal_id
    engine = create_database_engine(settings.parsed_database_url(), statement_timeout_ms=30_000)
    try:
        if args.command == "run":
            with single_flight(engine, key=ENTITY_PROPOSALS_LOCK_KEY) as held:
                if not held:
                    _print({"refused": "lock_held"})
                    return 1
                report = entity_proposal_pass(settings, engine).run(principal)
            _print({"counts": dict(report.counts)})
            return 0
        with _read_only(engine) as reader:
            lines = coverage_lines(
                reader, principal, settings.entity_proposals_exclude_ids, utc_now()
            )
        for line in lines:
            _print(line)
        return 0
    except Exception:
        # Never a traceback: a driver error can quote a value. One closed code instead.
        _print({"refused": "run_failed"})
        return 1
    finally:
        engine.dispose()


if __name__ == "__main__":  # pragma: no cover - the command line
    raise SystemExit(main())

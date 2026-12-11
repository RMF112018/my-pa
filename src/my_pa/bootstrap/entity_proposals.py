"""WP-ELR-3a: the entity proposal composition and its operator CLI.

```text
PYTHONPATH=src python -m my_pa.bootstrap.entity_proposals run
PYTHONPATH=src python -m my_pa.bootstrap.entity_proposals coverage
PYTHONPATH=src python -m my_pa.bootstrap.entity_proposals apply
```

An operator command, not a capability: no MCP client can reach it. The cycles
plane composes the same `EntityProposalPass` (`apps/worker.py`) when
`MY_PA_ENTITY_PROPOSALS_ENABLED` is on.

* `run` is one proposal pass now, under the step's lock (`lock_held` while the
  cycle step holds it), with the configured budget, exclusions and kinds
  (`MY_PA_ENTITY_PROPOSALS_KINDS`, WP-ELR-3b); it prints the pass's counts. It
  does not need the switch (an operator may run one pass with the step off).
* `coverage` prints, from one read-only transaction that writes nothing: the
  party and attendee row totals (rows, unresolved/current, bound), the enabled
  kinds, a dry run of the candidate derivation for **both** kinds whatever is
  enabled (per kind: seen, candidates, ambiguous, no_match, excluded, how many
  candidates are already raised, whether the kind is enabled, and for attendees
  the rows the collapsed candidates cover), and the source-binding proposals per
  kind and state, and (WP-ELR-3c) whether the apply step is enabled and how
  many accepted party proposals are still unapplied. Counts only: no label, no
  address, no id.
* `apply` (WP-ELR-3c) is one apply pass now
  (`application.entity_proposal_apply`): every accepted-but-unapplied
  `bind_constraint_party` proposal, up to `MY_PA_ENTITY_PROPOSALS_MAX_PER_PASS`,
  bound through Constraint Management or closed `invalidated` as stale, under
  the apply step's lock. It refuses (`{"refused": "apply_disabled"}`, exit `1`)
  unless `MY_PA_ENTITY_PROPOSALS_APPLY_ENABLED` is on: while the switch is off,
  accepting stays intent only, for the step and the operator alike.

The Principal is the local operator (`local_principal`). Exit `0` done, `1`
refused, `2` usage (including `{"refused": "kinds_invalid"}`: an unknown name
in `MY_PA_ENTITY_PROPOSALS_KINDS`). Any failure prints `{"refused": "run_failed"}` only: no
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

from my_pa.application.entity_proposal_apply import ApplyWork, ConstraintPartyApplyPass
from my_pa.application.entity_proposals import (
    ALL_PROPOSAL_KINDS,
    EntityProposalPass,
    EntityProposalSettings,
    EntityProposalStore,
    candidates_by_kind,
)
from my_pa.bootstrap.gateway import local_principal
from my_pa.bootstrap.settings import Settings, load_settings
from my_pa.domain.common.time import utc_now
from my_pa.domain.relationship.proposal_payload import EntityProposalKind
from my_pa.domain.search.entity_proposals import parse_proposal_kinds
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.jobs.cycle_scheduler import advisory_lock_key, single_flight
from my_pa.infrastructure.persistence.entity_proposals import (
    SqlEntityProposalApplyUnitOfWork,
    SqlEntityProposalStore,
)

__all__ = [
    "ENTITY_PROPOSALS_LOCK_KEY",
    "ENTITY_PROPOSAL_APPLY_LOCK_KEY",
    "EntityProposalStoreError",
    "entity_proposal_apply_pass",
    "entity_proposal_pass",
    "main",
]

#: The session advisory-lock key the cycle step and `run` contend for.
ENTITY_PROPOSALS_LOCK_KEY: Final = advisory_lock_key(b"my-pa-entity-proposals")
#: WP-ELR-3c: the key the apply step and `apply` contend for.
ENTITY_PROPOSAL_APPLY_LOCK_KEY: Final = advisory_lock_key(b"my-pa-entity-proposal-apply")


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
    settings: Settings,
    engine: Engine,
    *,
    kinds: frozenset[EntityProposalKind] | None = None,
    clock: Callable[[], datetime] = utc_now,
) -> EntityProposalPass:
    """The pass, bounded by `MY_PA_ENTITY_PROPOSALS_MAX_PER_PASS`.

    `kinds` defaults to `MY_PA_ENTITY_PROPOSALS_KINDS`, parsed (a `ValueError`
    for an unknown name: the caller decides whether to fall back or refuse).
    """
    if kinds is None:
        kinds = parse_proposal_kinds(settings.entity_proposals_kinds)
    return EntityProposalPass(
        sessions=entity_proposal_sessions(engine),
        settings=EntityProposalSettings(
            max_proposals=settings.entity_proposals_max_per_pass,
            exclude=settings.entity_proposals_exclude_ids,
            kinds=kinds,
        ),
        clock=clock,
    )


def entity_proposal_apply_sessions(
    engine: Engine,
) -> Callable[[], AbstractContextManager[ApplyWork]]:
    """One Constraint Management transaction per session, with the binding store on it."""

    @contextmanager
    def session() -> Iterator[ApplyWork]:
        work = SqlEntityProposalApplyUnitOfWork(engine)
        try:
            with work:
                yield work
        except SQLAlchemyError:
            raise EntityProposalStoreError("store_failed") from None

    return session


def entity_proposal_apply_pass(
    settings: Settings, engine: Engine, *, clock: Callable[[], datetime] = utc_now
) -> ConstraintPartyApplyPass:
    """The WP-ELR-3c apply pass, bounded by `MY_PA_ENTITY_PROPOSALS_MAX_PER_PASS`."""
    return ConstraintPartyApplyPass(
        sessions=entity_proposal_apply_sessions(engine),
        max_per_pass=settings.entity_proposals_max_per_pass,
        clock=clock,
    )


def _print(document: Mapping[str, object]) -> None:
    print(json.dumps(document, sort_keys=True, default=str), flush=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="entity_proposals", description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="one proposal pass now")
    commands.add_parser("coverage", help="row totals, a read-only dry run, proposals by state")
    commands.add_parser("apply", help="one apply pass of accepted constraint-party bindings")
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
    store: SqlEntityProposalStore,
    principal: str,
    exclude: frozenset[str],
    now: datetime,
    enabled: frozenset[EntityProposalKind] = frozenset(ALL_PROPOSAL_KINDS),
    apply_enabled: bool = False,
) -> list[dict[str, object]]:
    """The `coverage` lines (module docstring). Counts only.

    The dry run derives both kinds whatever `enabled` says, so an operator sees
    what enabling attendees would raise before enabling it.
    """
    derived = candidates_by_kind(store, principal, now, exclude, frozenset(ALL_PROPOSAL_KINDS))
    raised = store.raised_digests(principal)
    dry_run: dict[str, dict[str, object]] = {}
    for kind, (candidates, counts) in derived.items():
        dry_run[kind.value] = {
            **{name: int(counts.get(name, 0)) for name in sorted(counts)},
            "candidates": len(candidates),
            "already_raised": sum(1 for candidate in candidates if candidate.digest in raised),
            "enabled": kind in enabled,
        }
    return [
        {"rows": dict(sorted(store.row_totals(principal).items()))},
        {"enabled_kinds": sorted(kind.value for kind in enabled)},
        {"dry_run": dry_run},
        {"proposals": store.proposal_states(principal)},
        {
            "apply": {
                "enabled": apply_enabled,
                "accepted_unapplied": store.accepted_unapplied_count(principal),
            }
        },
    ]


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    settings = load_settings()
    try:
        kinds = parse_proposal_kinds(settings.entity_proposals_kinds)
    except ValueError:
        # The operator is present: refuse rather than silently fall back.
        _print({"refused": "kinds_invalid"})
        return 2
    principal = local_principal().principal_id
    engine = create_database_engine(settings.parsed_database_url(), statement_timeout_ms=30_000)
    try:
        if args.command == "run":
            with single_flight(engine, key=ENTITY_PROPOSALS_LOCK_KEY) as held:
                if not held:
                    _print({"refused": "lock_held"})
                    return 1
                report = entity_proposal_pass(settings, engine, kinds=kinds).run(principal)
            _print({"counts": dict(report.counts)})
            return 0
        if args.command == "apply":
            if not settings.entity_proposals_apply_enabled:
                _print({"refused": "apply_disabled"})
                return 1
            with single_flight(engine, key=ENTITY_PROPOSAL_APPLY_LOCK_KEY) as held:
                if not held:
                    _print({"refused": "lock_held"})
                    return 1
                applied = entity_proposal_apply_pass(settings, engine).apply_accepted(principal)
            _print({"counts": dict(applied.counts)})
            return 0
        with _read_only(engine) as reader:
            lines = coverage_lines(
                reader,
                principal,
                settings.entity_proposals_exclude_ids,
                utc_now(),
                kinds,
                settings.entity_proposals_apply_enabled,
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

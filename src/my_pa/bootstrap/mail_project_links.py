"""WP-MPL: the mail project link composition and its operator CLI.

```text
PYTHONPATH=src python -m my_pa.bootstrap.mail_project_links run
PYTHONPATH=src python -m my_pa.bootstrap.mail_project_links coverage
```

An operator command, not a capability: no MCP client can reach it. The cycles
plane composes the same `MailProjectLinkPass` (`apps/worker.py`).

* `run` is one link pass now, under the step's lock (`lock_held` while the cycle
  step holds it), with the configured budget (`MY_PA_MAIL_PROJECT_LINKS_MAX_PER_PASS`);
  it prints the pass's counts. It does not need `MY_PA_MAIL_PROJECT_LINKS_ENABLED`
  (an operator may backfill with the step off) and never needs a model.
* `coverage` prints two lines: `stored` (rows, rows per method, messages with
  rows, indexed messages and indexed messages whose chunks carry a Project) and
  `derived` (a read-only derivation under the current rules: messages, linked,
  links, links per method, ambiguous, conflicted, unlinked, tokens and ambiguous
  tokens). Nothing is written. Counts only: no subject, address, token or id.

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

from my_pa.application.mail_project_links import (
    MailProjectLinkPass,
    MailProjectLinkSettings,
    MailProjectLinkStore,
    derive_now,
)
from my_pa.bootstrap.gateway import local_principal
from my_pa.bootstrap.settings import Settings, load_settings
from my_pa.domain.common.time import utc_now
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.jobs.cycle_scheduler import advisory_lock_key, single_flight
from my_pa.infrastructure.persistence.mail_project_links import SqlMailProjectLinkStore

__all__ = [
    "MAIL_PROJECT_LINKS_LOCK_KEY",
    "MailProjectLinkStoreError",
    "mail_project_link_pass",
    "main",
]

#: The session advisory-lock key the cycle step and `run` contend for.
MAIL_PROJECT_LINKS_LOCK_KEY: Final = advisory_lock_key(b"my-pa-mail-project-links")


class MailProjectLinkStoreError(Exception):
    """The link store failed. Raised in place of the driver's error, never chained,
    so no server detail (which can quote a value) travels further."""


def mail_project_link_sessions(
    engine: Engine,
) -> Callable[[], AbstractContextManager[MailProjectLinkStore]]:
    """One transaction per session over the link table."""

    @contextmanager
    def session() -> Iterator[MailProjectLinkStore]:
        try:
            with engine.begin() as connection:
                yield SqlMailProjectLinkStore(connection)
        except SQLAlchemyError:
            raise MailProjectLinkStoreError("store_failed") from None

    return session


def mail_project_link_pass(
    settings: Settings, engine: Engine, *, clock: Callable[[], datetime] = utc_now
) -> MailProjectLinkPass:
    """The link pass, bounded by `MY_PA_MAIL_PROJECT_LINKS_MAX_PER_PASS`."""
    return MailProjectLinkPass(
        sessions=mail_project_link_sessions(engine),
        settings=MailProjectLinkSettings(max_writes=settings.mail_project_links_max_per_pass),
        clock=clock,
    )


def _print(document: Mapping[str, object]) -> None:
    print(json.dumps(document, sort_keys=True, default=str), flush=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mail_project_links", description=(__doc__ or "").split("\n")[0]
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="one link pass now")
    commands.add_parser("coverage", help="stored and derived counts; writes nothing")
    return parser


@contextmanager
def _read_only(engine: Engine) -> Iterator[SqlMailProjectLinkStore]:
    """One `READ ONLY` transaction, always rolled back: the CLI's reads write nothing."""
    try:
        with engine.connect() as connection:
            connection.execute(text("SET TRANSACTION READ ONLY"))
            try:
                yield SqlMailProjectLinkStore(connection)
            finally:
                connection.rollback()
    except SQLAlchemyError:
        raise MailProjectLinkStoreError("store_failed") from None


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    settings = load_settings()
    principal = local_principal().principal_id
    engine = create_database_engine(settings.parsed_database_url(), statement_timeout_ms=120_000)
    try:
        if args.command == "run":
            with single_flight(engine, key=MAIL_PROJECT_LINKS_LOCK_KEY) as held:
                if not held:
                    _print({"refused": "lock_held"})
                    return 1
                report = mail_project_link_pass(settings, engine).run(principal)
            _print({"counts": dict(sorted(report.counts.items()))})
            return 0 if "run_failed" not in report.counts else 1
        with _read_only(engine) as reader:
            stored = reader.coverage(principal)
            derived = derive_now(reader, principal, utc_now()).counts
        _print({"stored": dict(sorted(stored.items()))})
        _print({"derived": dict(sorted(derived.items()))})
        return 0
    except Exception:
        # Never a traceback: a driver error can quote a value. One closed code instead.
        _print({"refused": "run_failed"})
        return 1
    finally:
        engine.dispose()


if __name__ == "__main__":  # pragma: no cover - the command line
    raise SystemExit(main())

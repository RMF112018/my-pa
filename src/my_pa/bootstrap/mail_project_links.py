"""WP-MPL: the mail project link composition and its operator CLI.

```text
PYTHONPATH=src python -m my_pa.bootstrap.mail_project_links run
PYTHONPATH=src python -m my_pa.bootstrap.mail_project_links coverage
```

An operator command, not a capability: no MCP client can reach it. The cycles
plane composes the same `MailProjectLinkPass` (`apps/worker.py`).

* `run` finishes the current sweep now, under the step's lock (`lock_held` while
  the cycle step holds it): bounded passes (`MY_PA_MAIL_PROJECT_LINKS_MAX_PER_PASS`
  messages each, one transaction per key range) from the stored cursor until the
  sweep reaches the last message (from the first message when no sweep is under
  way). It prints the counts, summed over the passes except the snapshot counts
  (`tokens`, `tokens_ambiguous`: the last pass's), and, on a failure, the stage and
  error class: a pass that stopped (`run_failed`), ranges skipped (`ranges_failed`,
  stage `range`) or no sweep completed within `MAX_RUN_PASSES` passes (error
  `sweep_incomplete`); each of those exits `1`. It does not need
  `MY_PA_MAIL_PROJECT_LINKS_ENABLED` (an operator may backfill with the step off)
  and never needs a model.
* `coverage` prints two lines: `stored` (rows, rows per method, messages with
  rows, indexed messages and indexed messages whose chunks carry a Project) and
  `derived` (a read-only derivation under the current rules, range by range:
  messages, linked, links, links per method, ambiguous, conflicted, unlinked,
  tokens and ambiguous tokens). Nothing is written. Counts only: no subject,
  address, token or id.

The Principal is the local operator (`local_principal`). Exit `0` done, `1`
refused, `2` usage. Any failure prints `{"refused": "run_failed"}` only: no
traceback and no database error text (a CHECK's DETAIL can quote a value).
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from datetime import datetime
from typing import Final

from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError

from my_pa.application.mail_project_links import (
    DEFAULT_RANGE_SIZE,
    SNAPSHOT_COUNTS,
    MailProjectLinkPass,
    MailProjectLinkSettings,
    MailProjectLinkStore,
    derive_range,
)
from my_pa.bootstrap.gateway import local_principal
from my_pa.bootstrap.settings import Settings, load_settings
from my_pa.domain.common.time import utc_now
from my_pa.domain.search.mail_project_links import project_tokens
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


#: The most passes one `run` takes to finish a sweep (a guard, far above any mailbox).
MAX_RUN_PASSES: Final = 10_000


class MailProjectLinkStoreError(Exception):
    """The link store failed. Raised in place of the driver's error, never chained,
    so no server detail (which can quote a value) travels further. `code` is the
    driver error's class name (e.g. `QueryCanceled`), a closed code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _store_error(exc: SQLAlchemyError) -> MailProjectLinkStoreError:
    original = getattr(exc, "orig", None)
    return MailProjectLinkStoreError(type(original if original is not None else exc).__name__)


def mail_project_link_sessions(
    engine: Engine,
) -> Callable[[], AbstractContextManager[MailProjectLinkStore]]:
    """One transaction per session over the link table."""

    @contextmanager
    def session() -> Iterator[MailProjectLinkStore]:
        try:
            with engine.begin() as connection:
                yield SqlMailProjectLinkStore(connection)
        except SQLAlchemyError as exc:
            raise _store_error(exc) from None

    return session


def mail_project_link_pass(
    settings: Settings, engine: Engine, *, clock: Callable[[], datetime] = utc_now
) -> MailProjectLinkPass:
    """The link pass, bounded by `MY_PA_MAIL_PROJECT_LINKS_MAX_PER_PASS` messages."""
    return MailProjectLinkPass(
        sessions=mail_project_link_sessions(engine),
        settings=MailProjectLinkSettings(max_messages=settings.mail_project_links_max_per_pass),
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
    except SQLAlchemyError as exc:
        raise _store_error(exc) from None


def _derived(reader: SqlMailProjectLinkStore, principal: str) -> dict[str, int]:
    """The rules' counts over every message, range by range, writing nothing."""
    tokens, ambiguous = project_tokens(reader.projects(principal))
    counts: Counter[str] = Counter({"tokens": len(tokens), "tokens_ambiguous": ambiguous})
    after: str | None = None
    now = utc_now()
    while True:
        ids = reader.range_ids(principal, after, DEFAULT_RANGE_SIZE)
        if not ids:
            break
        counts.update(derive_range(reader, principal, tokens, ids, now).counts)
        if len(ids) < DEFAULT_RANGE_SIZE:
            break
        after = ids[-1]
    return dict(counts)


def _run(settings: Settings, engine: Engine, principal: str) -> dict[str, object]:
    """Passes until the sweep completes, a pass stops, or `MAX_RUN_PASSES` run out."""
    links = mail_project_link_pass(settings, engine)
    total: Counter[str] = Counter()
    failure: tuple[str | None, str] | None = None
    for _ in range(MAX_RUN_PASSES):
        report = links.run(principal)
        for name, value in report.counts.items():
            if name in SNAPSHOT_COUNTS:
                total[name] = value
            else:
                total[name] += value
        if report.error is not None:
            failure = (report.stage, report.error)
        if report.counts.get("run_failed") or report.counts.get("sweep_completed"):
            break
    else:
        failure = ("run", "sweep_incomplete")
    outcome: dict[str, object] = {"counts": dict(sorted(total.items()))}
    if failure is not None:
        outcome["stage"], outcome["error"] = failure
    return outcome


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
                outcome = _run(settings, engine, principal)
            _print(outcome)
            return 1 if "error" in outcome else 0
        with _read_only(engine) as reader:
            stored = reader.coverage(principal)
            derived = _derived(reader, principal)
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

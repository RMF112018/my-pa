"""WP-SUS-2: the standup signal reader composition and its operator CLI.

```text
PYTHONPATH=src python -m my_pa.bootstrap.standup_signals run
PYTHONPATH=src python -m my_pa.bootstrap.standup_signals export MEETING_ID|latest
```

An operator command, not a capability. `run` is one signal pass now (it needs
`MY_PA_LOCAL_MODEL_ENABLED`); it prints the pass's counts only. `export` prints the
latest run's signals of a standup as one JSON document, the input the replay
harness (`scripts/standup_signal_replay.py`) reads; it carries drafted text, so
write it outside the repository. Any failure prints `{"refused": "run_failed"}`
only: no traceback and no database error text.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager

from sqlalchemy import Engine
from sqlalchemy.engine import Connection

from my_pa.application.standup_signals import StandupSignalPass, StandupSignalSettings
from my_pa.bootstrap.communications_ingest import ingest_workspace_stores
from my_pa.bootstrap.gateway import local_principal
from my_pa.bootstrap.local_model import local_model
from my_pa.bootstrap.settings import Settings, load_settings
from my_pa.domain.meeting.standup_notebook import parse_project_map
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.persistence.embedding_chunks import SqlChunkRepository
from my_pa.infrastructure.persistence.standup_signals import SqlStandupSignalStore

__all__ = ["main", "standup_signal_pass", "standup_signal_store"]


def standup_signal_store(
    engine: Engine,
) -> Callable[[], AbstractContextManager[SqlStandupSignalStore]]:
    """One transaction per session over the signal tables (`standup_signals.*`)."""

    @contextmanager
    def session() -> Iterator[SqlStandupSignalStore]:
        with engine.begin() as connection:
            yield SqlStandupSignalStore(connection)

    return session


class _StandupSession:
    """WP-SUS-2: the signal store and the index over one transaction."""

    def __init__(self, connection: Connection) -> None:
        self.store = SqlStandupSignalStore(connection)
        self.index = SqlChunkRepository(connection)


def standup_signal_pass(
    settings: Settings, engine: Engine, *, eager: bool = False
) -> StandupSignalPass:
    """WP-SUS-2: the standup signal pass, bounded by its own budget.

    It writes no audit row: its signals are drafts a person reviews through
    `standup_signals.review`, which is audited. The notebook transcriptions are
    read through the configured files workspace store, never a host path.
    """

    @contextmanager
    def session() -> Iterator[_StandupSession]:
        with engine.begin() as connection:
            yield _StandupSession(connection)

    series = settings.standup_signals_series_id or settings.meeting_notebooks_standup_series_id
    return StandupSignalPass(
        sessions=session,
        files=ingest_workspace_stores(settings, engine, eager=eager),
        model=local_model(settings),
        embed_model=settings.local_model_embed_model,
        judge_model=settings.local_model_judge_model,
        settings=StandupSignalSettings(
            workspace_id=settings.standup_signals_workspace_id,
            notebook_prefix=settings.standup_signals_notebook_prefix,
            vocabulary=parse_project_map(settings.standup_signals_project_map),
            series_ids=(series,) if series else (),
            lookback_days=settings.standup_signals_lookback_days,
            max_items=settings.standup_signals_max_items,
            max_seconds=float(settings.standup_signals_max_seconds),
            match_threshold=settings.standup_signals_match_threshold,
            mail_min_score=settings.standup_signals_mail_min_score,
            max_mail_per_item=settings.standup_signals_max_mail_per_item,
        ),
    )


def _print(document: object) -> None:
    print(json.dumps(document, sort_keys=True, default=str), flush=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="standup_signals", description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="one signal pass now")
    export = commands.add_parser("export", help="the latest run's signals of a standup")
    export.add_argument("meeting_id")
    args = parser.parse_args(argv)
    settings = load_settings()
    principal = local_principal().principal_id
    engine = create_database_engine(settings.parsed_database_url(), statement_timeout_ms=30_000)
    try:
        if args.command == "run":
            if not settings.local_model_enabled:
                _print({"refused": "local_model_disabled"})
                return 1

            report = standup_signal_pass(settings, engine).sweep(principal)
            _print({"counts": dict(report.counts)})
            return 0
        with standup_signal_store(engine)() as store:
            meeting = None if args.meeting_id == "latest" else args.meeting_id
            run = store.latest_run(principal, meeting)
            if run is None:
                _print({"refused": "no_run"})
                return 1
            _print(
                {
                    "meeting_id": run.meeting_id,
                    "run_id": run.run_id,
                    "snapshot_id": run.snapshot_id,
                    "signals": store.run_signals(principal, run.run_id),
                }
            )
        return 0
    except Exception:
        _print({"refused": "run_failed"})
        return 1
    finally:
        engine.dispose()


if __name__ == "__main__":  # pragma: no cover - the command line
    raise SystemExit(main())

"""A database whose `clock_timestamp()` is a test's own clock.

The product asks PostgreSQL itself whether a lease is over. So that a test can move time
without touching the product, an engine from `fictional_engine` finds a function of that
name in a schema of the throwaway database before it finds the real one.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Engine, create_engine, text

__all__ = ["DatabaseClock", "fictional_engine"]


def fictional_engine(url: str, **more: object) -> Engine:
    options = {"options": "-c search_path=fictional,pg_catalog,public"}
    return create_engine(url, connect_args=options, **more)  # type: ignore[arg-type]


class DatabaseClock:
    """The clock of the database, to be set and read like the in-memory `Clock`."""

    def __init__(self, engine: Engine, now: datetime) -> None:
        self._engine = engine
        with engine.begin() as connection:
            connection.execute(text("CREATE SCHEMA IF NOT EXISTS fictional"))
            connection.execute(text("CREATE TABLE IF NOT EXISTS fictional.clock (at timestamptz)"))
            connection.execute(text("DELETE FROM fictional.clock"))
            connection.execute(text("INSERT INTO fictional.clock VALUES (:at)"), {"at": now})
            connection.execute(
                text(
                    "CREATE OR REPLACE FUNCTION fictional.clock_timestamp() RETURNS timestamptz "
                    "LANGUAGE sql VOLATILE AS 'SELECT at FROM fictional.clock'"
                )
            )
        self._now = now

    @property
    def now(self) -> datetime:
        return self._now

    @now.setter
    def now(self, at: datetime) -> None:
        with self._engine.begin() as connection:
            connection.execute(text("UPDATE fictional.clock SET at = :at"), {"at": at})
        self._now = at

    def __call__(self) -> datetime:
        return self._now

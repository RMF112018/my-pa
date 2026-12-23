"""The MasterFormat reference catalog's tables, read and replaced (WP-NIX-5).

`read_catalog` returns the most recently loaded edition (`CsiCatalog`), or
`None` while none is loaded; the classifier then produces no CSI value.
`replace_catalog` writes one edition whole in the caller's transaction: the
edition row is upserted and its codes are deleted and re-inserted, so a
reload never leaves a mix of two files. Global reference data: no Principal.
"""

from __future__ import annotations

from datetime import datetime
from typing import Final

from sqlalchemy import Connection, delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from my_pa.domain.project_documents.csi_catalog import CsiCatalog, CsiEntry
from my_pa.infrastructure.persistence.tables import masterformat_codes, masterformat_editions

__all__ = ["read_catalog", "replace_catalog"]

_BATCH: Final = 1000


def read_catalog(connection: Connection) -> CsiCatalog | None:
    """The most recently loaded edition, or `None`."""
    editions = masterformat_editions
    row = connection.execute(
        select(editions.c.edition, editions.c.source_sha256)
        .order_by(editions.c.loaded_at.desc(), editions.c.edition)
        .limit(1)
    ).first()
    if row is None:
        return None
    codes = masterformat_codes
    entries = [
        CsiEntry(r.code, r.title, int(r.level), r.division, r.division_title)
        for r in connection.execute(
            select(
                codes.c.code, codes.c.title, codes.c.level, codes.c.division, codes.c.division_title
            )
            .where(codes.c.edition == row.edition)
            .order_by(codes.c.code)
        )
    ]
    return CsiCatalog.of(row.edition, row.source_sha256, entries) if entries else None


def replace_catalog(connection: Connection, catalog: CsiCatalog, loaded_at: datetime) -> int:
    """Write `catalog` as its edition, replacing any earlier load of it. Returns the code count."""
    entries = list(catalog.entries.values())
    statement = pg_insert(masterformat_editions).values(
        edition=catalog.edition,
        source_sha256=catalog.source_sha256,
        code_count=len(entries),
        loaded_at=loaded_at,
    )
    connection.execute(
        statement.on_conflict_do_update(
            index_elements=[masterformat_editions.c.edition],
            set_={
                "source_sha256": statement.excluded.source_sha256,
                "code_count": statement.excluded.code_count,
                "loaded_at": statement.excluded.loaded_at,
            },
        )
    )
    connection.execute(
        delete(masterformat_codes).where(masterformat_codes.c.edition == catalog.edition)
    )
    rows = [
        {
            "edition": catalog.edition,
            "code": entry.code,
            "title": entry.title,
            "level": entry.level,
            "division": entry.division,
            "division_title": entry.division_title,
        }
        for entry in entries
    ]
    for start in range(0, len(rows), _BATCH):
        connection.execute(masterformat_codes.insert(), rows[start : start + _BATCH])
    return len(rows)

"""An ended publication has nothing waiting (BWFP WP2 R02, finding C02).

A cancel or an expiry closed the header and left its directories
`waiting_parent`. Rows are read on separate connections after the commit; the
ledger, the locks, the database and the processes are real. C01 is in
`test_file_publication_capacity.py`.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError

from my_pa.application.file_publication import (
    PublicationCreator,
)
from my_pa.domain.files.publication_ledger import AttemptOutcome
from my_pa.infrastructure.persistence.tables import FILE_PUBLICATION_PARENT_OUTCOMES
from tests.database.file_publication_harness import (
    CREATOR,
    PRINCIPAL,
    T0,
    Bench,
    entry,
    killed,
    spawn,
)

pytestmark = pytest.mark.database

OTHER_CLIENT = "remote_client:gcrt_" + "b" * 40
SECOND = PublicationCreator(PRINCIPAL, OTHER_CLIENT)
SHARED: dict[str, Any] = {"budgets": {"shared": 1}}
SPLIT_AREAS = {"direct/target": "a", "direct/state": "a", "work/target": "b", "work/state": "b"}
MINUTE = 60
DAY = 24 * 3600
Say = Callable[[str, object], None]


def _url(bench: Bench) -> str:
    return str(bench.engine.url.render_as_string(hide_password=False))


# ---- C02: an ended publication has nothing waiting ----------------------------------------------

NESTED = ("d/e/a", "d/e/b", "d/c", "f/g/h", "top")
PARENTS = ["d", "d/e", "f", "f/g"]


def _parents(bench: Bench, publication: str) -> dict[str, str]:
    return {
        row["path"]: row["outcome"] for row in bench.rows("file_publication_parents", publication)
    }


def _ended(bench: Bench, publication: str, state: str, say: Say | None = None) -> None:
    """The committed rows agree: nothing undecided, one terminal event, no space doubled."""
    (header,) = bench.rows("file_publications", publication)
    parents = bench.rows("file_publication_parents", publication)
    items = bench.rows("file_publication_items", publication)
    outbox = bench.rows("file_publication_outbox", publication, "topic = 'settled'")
    if say is not None:
        say("state", header["state"])
        say("parents", json.dumps(sorted((row["path"], row["outcome"]) for row in parents)))
        say("items", json.dumps(sorted((row["item_id"], row["state"]) for row in items)))
        say("settled_events", len(outbox))
    assert header["state"] == state
    assert header["settled_at"] is not None
    assert not [row["path"] for row in parents if row["outcome"] in ("pending", "waiting_parent")]
    assert not [row["path"] for row in parents if row["settled_at"] is None]
    assert not [row["item_id"] for row in items if row["settled_at"] is None]
    assert {row["outcome"] for row in parents} <= FILE_PUBLICATION_PARENT_OUTCOMES
    assert len(outbox) == 1
    seen = bench.ledger.status(CREATOR, publication)
    assert seen["state"] == state
    assert not {each["outcome"] for each in seen["parents"]} & {"pending", "waiting_parent"}


@pytest.mark.parametrize("way", ["open", "sealed", "swept", "expired on a call"])
@pytest.mark.parametrize("workspace", ["direct", "work"])
def test_an_end_before_any_lease_settles_every_directory(
    bench: Bench, way: str, workspace: str, record_property: Say
) -> None:
    if way == "sealed":
        publication = bench.sealed(NESTED, workspace=workspace)
    else:
        publication = bench.begin([entry(path) for path in NESTED], workspace=workspace)
    assert _parents(bench, publication) == dict.fromkeys(PARENTS, "waiting_parent")
    total = bench.space(publication)["held"]
    if way in ("open", "sealed"):
        bench.at += MINUTE
        answer = bench.ledger.cancel(CREATOR, publication)
        assert (answer["disposition"], answer["changed"]) == ("CANCELLED", True)
        state = "CANCELLED"
    else:
        bench.at += DAY + 1
        if way == "swept":
            assert bench.ledger.sweep(PRINCIPAL)["expired"] == 1
        else:
            bench.ledger.cancel(CREATOR, publication)
        state = "EXPIRED"
    ended_at = bench.now()
    _ended(bench, publication, state, record_property)
    rows = bench.rows("file_publication_parents", publication)
    assert {row["outcome"] for row in rows} == {"cancelled"}
    assert {row["settled_at"] for row in rows} == {ended_at}
    (header,) = bench.rows("file_publications", publication)
    # Again: a repeated cancel, a restarted service, and three sweeps change nothing more.
    again = Bench(bench.engine, bench.base, at=bench.at + 5)
    assert again.ledger.cancel(CREATOR, publication) == {"disposition": state, "changed": False}
    for _ in range(3):
        again.ledger.sweep(PRINCIPAL)
    assert again.ledger.sweep(PRINCIPAL) == {"expired": 0, "released": 0}
    assert bench.rows("file_publications", publication) == [header]
    assert bench.space(publication) == {"released": total}
    _ended(again, publication, state)


@pytest.mark.parametrize("die", ["before", "after"])
def test_a_cancel_is_one_fact(bench: Bench, die: str) -> None:
    publication = bench.sealed(NESTED)
    tables = ("publications", "publication_parents", "publication_items",
              "publication_outbox", "publication_reservations")  # fmt: skip

    def rows() -> list[Any]:
        return [sorted(bench.rows(f"file_{table}"), key=str) for table in tables]

    before = rows()
    options = {"url": _url(bench), "base": str(bench.base), "publication": publication}
    killed("cancel", {**options, "die": die})
    if die == "before":
        assert rows() == before
    else:
        _ended(bench, publication, "CANCELLED")
    answer = bench.ledger.cancel(CREATOR, publication)
    assert (answer["disposition"], answer["changed"]) == ("CANCELLED", die == "before")
    _ended(bench, publication, "CANCELLED")


@pytest.mark.parametrize("made", [True, False])
def test_a_cancel_keeps_the_directories_that_were_settled(bench: Bench, made: bool) -> None:
    """A made directory is a real effect: `PARTIAL`. A found one is not."""
    publication = bench.sealed(NESTED)
    if not made:
        (bench.roots["direct"] / "d").mkdir()
    lease = bench.claim()
    bench.apply_directory(lease, "d")
    kept = bench.rows("file_publication_parents", publication, "path = 'd'")
    assert kept[0]["outcome"] == ("created" if made else "reused")
    assert bench.ledger.cancel(CREATOR, publication)["disposition"] == "CANCEL_REQUESTED"
    assert bench.ledger.refresh(lease) == ("PARTIAL" if made else "CANCELLED")
    _ended(bench, publication, "PARTIAL" if made else "CANCELLED")
    assert bench.rows("file_publication_parents", publication, "path = 'd'") == kept
    others = {path: "cancelled" for path in PARENTS if path != "d"}
    assert _parents(bench, publication) == {"d": kept[0]["outcome"], **others}
    bench.ledger.sweep(PRINCIPAL)
    block = bench.stores["direct"].storage_observation().block_size
    assert bench.space(publication).get("transferred") == ((block, 1) if made else None)
    assert "held" not in bench.space(publication)


@pytest.mark.parametrize("outcome", ["created", "reused", "denied", "indeterminate"])
def test_an_early_end_gives_way_to_a_settled_directory(bench: Bench, outcome: str) -> None:
    """No operation settles a directory before a lease; the row is forged to show the rule."""
    publication = bench.begin([entry(path) for path in NESTED])
    with bench.engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE knowledge.file_publication_parents SET outcome = :o, "
                "settled_at = to_timestamp(:t) WHERE path = 'd'"
            ),
            {"o": outcome, "t": T0},
        )
    kept = bench.rows("file_publication_parents", publication, "path = 'd'")
    state = "PARTIAL" if outcome in ("created", "indeterminate") else "CANCELLED"
    assert bench.ledger.cancel(CREATOR, publication)["disposition"] == state
    _ended(bench, publication, state)
    assert bench.rows("file_publication_parents", publication, "path = 'd'") == kept


def test_a_cancel_keeps_installed_and_uncertain_files(bench: Bench) -> None:
    publication = bench.sealed(NESTED)
    lease = bench.claim()
    assert bench.apply_direct(lease, "top") == "APPLYING"
    bench.apply_directory(lease, "d")
    unsure = bench.ledger.start_attempt(lease, "d.c")
    bench.ledger.cancel(CREATOR, publication)
    assert unsure.attempt_id is not None
    bench.ledger.settle_attempt(lease, unsure.attempt_id, AttemptOutcome.INDETERMINATE)
    _ended(bench, publication, "PARTIAL")
    states = {row["item_id"]: row["state"] for row in bench.rows("file_publication_items")}
    assert states == {"top": "verified", "d.c": "indeterminate", "d.e.a": "cancelled",
                      "d.e.b": "cancelled", "f.g.h": "cancelled"}  # fmt: skip
    before = bench.space(publication)["retained"]
    for _ in range(2):
        bench.ledger.sweep(PRINCIPAL)
    assert bench.space(publication)["retained"] == before


def test_a_directory_settles_once(bench: Bench) -> None:
    publication = bench.sealed(NESTED)
    lease = bench.claim()
    bench.apply_directory(lease, "d")
    space = bench.space(publication)
    with pytest.raises(DBAPIError, match="settled"):
        bench.ledger.settle_parent(lease, "d", "cancelled")
    assert _parents(bench, publication)["d"] == "created"
    assert bench.space(publication) == space


@pytest.mark.parametrize("other", ["cancel", "settle_parent", "sweep"])
def test_simultaneous_ends_have_one_terminal_event(bench: Bench, other: str) -> None:
    common: dict[str, Any] = {"url": _url(bench), "base": str(bench.base)}
    states = {"CANCELLED"}
    if other == "sweep":
        publication = bench.begin([entry(path) for path in NESTED])
        bench.at = common["at"] = T0 + DAY + 1
        states = {"EXPIRED"}
    else:
        publication = bench.sealed(NESTED)
    common["publication"] = publication
    lease = None
    if other == "settle_parent":
        lease = bench.claim()
        common |= {"worker": lease.worker, "fence": lease.fence, "path": "d", "outcome": "denied"}
    total = bench.space(publication)["held"]
    _tolerant(["cancel", other], common)
    if lease is not None and bench.leased(lease):
        bench.ledger.refresh(lease)
    (header,) = bench.rows("file_publications", publication)
    assert header["state"] in states
    _ended(bench, publication, header["state"])
    for _ in range(2):
        bench.ledger.sweep(PRINCIPAL)
    assert bench.space(publication) == {"released": total}


def _tolerant(jobs: Sequence[str], options: dict[str, Any]) -> None:
    """Both at one instant; whichever came second may be refused by the settled row."""
    start = time.time() + 4.0
    children = [spawn(job, {**options, "start": start}) for job in jobs]
    done = [(child.communicate(timeout=60), child.returncode) for child in children]
    assert done[0][1] == 0, done[0][0][1][-2000:]
    assert done[1][1] == 0 or "settled" in done[1][0][1], done[1][0][1][-2000:]


@pytest.fixture
def bench(migrated_engine: Engine, tmp_path: Path) -> Bench:
    return Bench(migrated_engine, tmp_path)

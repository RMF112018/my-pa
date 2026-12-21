"""One disk has one budget, and an ended publication has nothing waiting (BWFP WP2 R02).

C01: two workspaces on one device, configured as two pools, were each admitted
against the whole of it. C02: a cancel or an expiry closed the header and left
its directories `waiting_parent`. Rows are read on separate connections after
the commit. Sizes are declared, never written: `Bench.disks` injects how much is
free and, for a second disk, its device and size; the ledger, the locks, the
database and the processes are real.
"""

# ruff: noqa: ANN401 - options and patched calls are of any type
from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError

from my_pa.application.file_publication import (
    FilePublicationLedger,
    PublicationCreator,
    PublicationLease,
)
from my_pa.contracts.ports import FileWorkspaceUnavailableError
from my_pa.domain.files.publication import PublicationRefusal
from my_pa.domain.files.publication_ledger import AttemptOutcome, PublicationLimits
from my_pa.infrastructure.persistence.file_publications import _ADMISSION_LOCK
from my_pa.infrastructure.persistence.tables import FILE_PUBLICATION_PARENT_OUTCOMES
from tests.database.file_publication_harness import (
    CREATOR,
    LOCAL,
    PRINCIPAL,
    T0,
    Bench,
    entry,
    key,
    killed,
    pools_of,
    request,
    spawn,
    together,
)

pytestmark = pytest.mark.database

OTHER_CLIENT = "remote_client:gcrt_" + "b" * 40
SECOND = PublicationCreator(PRINCIPAL, OTHER_CLIENT)
SHARED: dict[str, Any] = {"budgets": {"shared": 1}}
SPLIT_AREAS = {"direct/target": "a", "direct/state": "a", "work/target": "b", "work/state": "b"}
MINUTE = 60
DAY = 24 * 3600
Say = Callable[[str, object], None]


class Disk:
    """Units of two blocks, so a declared file can weigh exactly what a case says."""

    def __init__(self, engine: Engine, base: Path) -> None:
        self.engine, self.base = engine, base
        seen = Bench(engine, base).stores["direct"].storage_observation()
        self.device, self.block, self.unit = seen.device, seen.block_size, 2 * seen.block_size
        self.total = getattr(seen, "total_bytes", 0)

    def bench(self, pools: dict[str, Any], **more: Any) -> Bench:
        limits = PublicationLimits(admitting=True, lease_seconds=600)
        return Bench(self.engine, self.base, pools=pools_of(pools), limits=limits, **more)

    def _file(self, name: str, blocks: int) -> dict[str, Any]:
        """A declared file whose stage and install hold `blocks` each."""
        return {**entry(name), "byte_length": (blocks - 1) * self.block}

    def direct(self, units: int, name: str = "x") -> list[dict[str, Any]]:
        return [self._file(name, units)]

    def work(self, units: int, name: str = "y") -> list[dict[str, Any]]:
        """Two files; each also holds one block for its approval request."""
        return [self._file(name + "1", units // 2), self._file(name + "2", units // 2 - 1)]

    def split(self, *, budget: int = 100, **more: Any) -> dict[str, Any]:
        size = budget * self.unit
        return {"budgets": {"a": size, "b": size}, "areas": SPLIT_AREAS, **more}

    def shared(self, budget: int = 100) -> dict[str, Any]:
        return {"budgets": {"shared": budget * self.unit}}

    def two_disks(self, *, budget: int = 100) -> dict[str, Any]:
        volumes = {"a": self.total, "b": self.total + self.unit}
        return self.split(budget=budget, volumes=volumes)

    def second(self, bench: Bench, units: int = 100) -> None:
        """`work` and its state on a second disk."""
        other = {"device": self.device + 1, "total_bytes": self.total + self.unit,
                 "free_bytes": units * self.unit}  # fmt: skip
        bench.disks(work=other, state=other)

    def free(self, bench: Bench, units: int, *names: str) -> None:
        for name in names or ("direct", "work", "state"):
            bench.disks(**{name: {"free_bytes": units * self.unit}})

    def held(self, bench: Bench) -> dict[str, float]:
        """Open reservations by pool, in units, read back from the committed rows."""
        found: dict[str, float] = {}
        for row in bench.rows("file_publication_reservations", where="closed_at IS NULL"):
            size = found.get(row["pool_id"], 0.0) + row["reserved_bytes"] / self.unit
            found[row["pool_id"]] = size
        return found


@pytest.fixture
def disk(migrated_engine: Engine, tmp_path: Path) -> Disk:
    return Disk(migrated_engine, tmp_path)


def _try(act: Callable[[], object]) -> str:
    try:
        act()
    except PublicationRefusal as refusal:
        return refusal.code
    except FileWorkspaceUnavailableError:
        return "unavailable"
    return "admitted"


def _begin(
    bench: Bench, workspace: str, entries: Sequence[dict[str, Any]], number: int = 0
) -> Callable[[], object]:
    who = CREATOR if workspace == "direct" else SECOND
    sent = request(entries, workspace=workspace, request_key=key(number))
    return lambda: bench.ledger.begin(who, sent)


def _whole(bench: Bench) -> None:
    """Every row belongs to a publication, and each has all of its own."""
    headers = {row["publication_id"] for row in bench.rows("file_publications")}
    for table in ("items", "parents", "reservations"):
        found = {row["publication_id"] for row in bench.rows(f"file_publication_{table}")}
        assert found <= headers
        assert table == "parents" or found == headers


# ---- C01: one disk, one budget ----------------------------------------------------------------


def test_two_workspaces_on_one_disk_never_hold_more_than_it_has(
    disk: Disk, record_property: Say
) -> None:
    """The reviewer's case: 100 free, 60 and 60, each workspace in its own pool.

    The device is real and really shared; only the 100 free units are injected.
    """
    bench = disk.bench(disk.split())
    disk.free(bench, 100)
    answers = [
        _try(_begin(bench, "direct", disk.direct(60))),
        _try(_begin(bench, "work", disk.work(60))),
    ]
    held = disk.held(bench)
    record_property("answers", json.dumps(answers))
    record_property("held_units", json.dumps(held))
    assert sum(held.values()) <= 100
    assert answers == ["admitted", "quota"] or answers == ["admissions_paused"] * 2
    _whole(bench)


def test_two_services_that_each_know_one_workspace_share_what_is_held(
    disk: Disk, record_property: Say
) -> None:
    """No map check can see this: each service's own configuration is consistent."""
    bench = disk.bench(disk.shared())
    disk.free(bench, 100)

    def alone(number: int, pool: str) -> FilePublicationLedger:
        name = ("direct", "work")[number]
        areas = {area: pool for area in SPLIT_AREAS if area.startswith(name)}
        return FilePublicationLedger(
            workspaces=[bench.spaces[number]],
            unit_of_work=bench.unit_of_work,
            pools=pools_of({"budgets": {pool: 100 * disk.unit}, "areas": areas}),
            limits=PublicationLimits(admitting=True),
            clock=bench.now,
        )

    first = _try(lambda: alone(0, "a").begin(CREATOR, request(disk.direct(60))))
    second = _try(
        lambda: alone(1, "b").begin(
            SECOND, request(disk.work(60), workspace="work", request_key=key(1))
        )
    )
    held = disk.held(bench)
    record_property("answers", json.dumps([first, second]))
    record_property("held_units", json.dumps(held))
    assert sum(held.values()) <= 100
    assert (first, second) == ("admitted", "quota")


def test_the_shared_default_admits_one_of_two(disk: Disk) -> None:
    bench = disk.bench(disk.shared())
    disk.free(bench, 100)
    assert _try(_begin(bench, "direct", disk.direct(60))) == "admitted"
    assert _try(_begin(bench, "work", disk.work(60))) == "quota"
    assert disk.held(bench) == {"shared": 60}


@pytest.mark.parametrize(
    "case", ["unvouched", "one size", "another volume", "one device", "unknown area"]
)
def test_a_split_that_is_not_borne_out_admits_nothing(disk: Disk, case: str) -> None:
    """Device numbers alone prove nothing: APFS and btrfs give one disk several."""
    pools = disk.two_disks()
    bench = disk.bench(pools)
    disk.second(bench)
    if case == "unvouched":
        pools = disk.split()
    elif case == "one size":
        pools = {**pools, "volumes": {"a": disk.total, "b": disk.total}}
        bench.disks(work={"total_bytes": disk.total}, state={"total_bytes": disk.total})
    elif case == "another volume":
        bench.disks(work={"total_bytes": disk.total + 9 * disk.unit})
    elif case == "one device":
        bench.disks(state={"device": disk.device})
    else:
        pools = {**pools, "areas": {**SPLIT_AREAS, "gone/target": "a"}}
    bench = disk.bench(pools)
    assert _try(_begin(bench, "direct", disk.direct(10))) == "admissions_paused"
    assert _try(_begin(bench, "work", disk.work(10))) == "admissions_paused"
    assert not any(bench.counts().values())


def test_two_real_disks_are_two_budgets(disk: Disk, record_property: Say) -> None:
    """Vouched for, on two devices of two sizes: each is full on its own."""
    bench = disk.bench(disk.two_disks())
    disk.free(bench, 100, "direct")
    disk.second(bench)
    assert _try(_begin(bench, "direct", disk.direct(60))) == "admitted"
    assert _try(_begin(bench, "work", disk.work(60))) == "admitted"
    assert disk.held(bench) == {"a": 60, "b": 60}
    assert _try(_begin(bench, "direct", disk.direct(41, "z"), 1)) == "quota"
    assert _try(_begin(bench, "direct", disk.direct(40, "z"), 1)) == "admitted"
    record_property("held_units", json.dumps(disk.held(bench)))


def test_a_workspace_that_cannot_be_read_stops_a_split_but_not_the_shared_pool(
    disk: Disk,
) -> None:
    bench = disk.bench(disk.two_disks())
    disk.second(bench)
    bench.disks(state={"missing": True})
    assert _try(_begin(bench, "direct", disk.direct(1))) == "unavailable"
    assert not any(bench.counts().values())
    assert _try(_begin(disk.bench(disk.shared()), "direct", disk.direct(1))) == "admitted"


# ---- C01: simultaneous, in separate processes ---------------------------------------------------


def _url(bench: Bench) -> str:
    return str(bench.engine.url.render_as_string(hide_password=False))


def _resizable(bench: Bench, disk: Disk, name: str, number: int) -> PublicationLease:
    """A claimed one-file publication; a resize then stands for an old file's size."""
    publication = bench.sealed([name], request_key=key(number))
    lease = bench.claim(f"worker-{name}")
    assert lease.publication_id == publication
    return lease


@pytest.mark.parametrize("pair", ["begin/begin", "begin/resize", "resize/resize"])
@pytest.mark.parametrize("map_", ["shared", "split"])
def test_simultaneous_growth_never_passes_the_disk(
    disk: Disk, pair: str, map_: str, record_property: Say
) -> None:
    """Two of 60 on one disk of 100, at one instant. A split map is refused outright."""
    bench = disk.bench(disk.shared())
    leases = [
        _resizable(bench, disk, name, 10 + number)
        for number, name in enumerate(("p", "q")[: pair.count("resize")])
    ]
    before = sum(disk.held(bench).values())
    disk.free(bench, 100 + int(before))
    pools = (disk.shared if map_ == "shared" else lambda size: disk.split(budget=size))(
        100 + int(before)
    )
    common = {"url": _url(bench), "base": str(bench.base), "pools": pools}
    jobs = [
        {**common, "publication": lease.publication_id, "worker": lease.worker,
         "fence": lease.fence, "item": name, "replaced": (2 * 60 - 1) * disk.block}
        for lease, name in zip(leases, ("p", "q"), strict=False)
    ]  # fmt: skip
    begins = [
        {**common, "request": request(disk.direct(60), request_key=key(1))},
        {**common, "client": OTHER_CLIENT,
         "request": request(disk.work(60), workspace="work", request_key=key(2))},
    ][: 2 - len(jobs)]  # fmt: skip
    if len(jobs) == 1:
        start = ["resize", "begin"]
        answers = _mixed(start, [jobs[0], begins[0]])
    else:
        answers = together("resize" if jobs else "begin", jobs or begins)
    after = sum(disk.held(bench).values())
    refused = [answer["error"] for answer in answers if "error" in answer]
    record_property("units", json.dumps({"before": before, "after": after, "refused": refused}))
    if map_ == "shared":
        assert refused == ["quota"]
        assert after == before + 60
    else:
        assert refused == ["admissions_paused"] * 2
        assert after == before
    _whole(bench)


def _mixed(names: Sequence[str], each: Sequence[dict[str, Any]]) -> list[Any]:
    start = time.time() + 4.0
    children = [
        spawn(job, {**options, "start": start}) for job, options in zip(names, each, strict=True)
    ]
    results = []
    for child in children:
        out, err = child.communicate(timeout=60)
        assert child.returncode == 0, err[-2000:]
        results.append(json.loads(out))
    return results


@pytest.mark.parametrize("change", ["free", "device"])
@pytest.mark.parametrize("act", ["begin", "resize"])
def test_a_disk_that_changed_while_a_request_waited_is_read_again(
    disk: Disk, act: str, change: str
) -> None:
    """Another session holds the admission lock while the disk fills, or is replaced."""
    bench = disk.bench(disk.two_disks())
    disk.free(bench, 100, "direct")
    disk.second(bench)
    if act == "resize":
        lease = _resizable(bench, disk, "p", 10)
        size = (2 * 60 - 1) * disk.block

        def run() -> object:
            return bench.ledger.resize(lease, "p", replaced_length=size)
    else:
        run = _begin(bench, "direct", disk.direct(60), 1)  # type: ignore[assignment]
    before = disk.held(bench)
    answers: list[str] = []
    worker = threading.Thread(target=lambda: answers.append(_try(run)))
    with bench.engine.connect() as holder:
        holder.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _ADMISSION_LOCK})
        worker.start()
        waiting = "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
        while not bench.scalar(waiting):
            worker.join(0.02)
            assert worker.is_alive(), answers
        if change == "free":
            disk.free(bench, 59, "direct")
        else:
            bench.disks(direct={"device": disk.device + 7, "total_bytes": 5 * disk.unit})
        holder.rollback()
    worker.join(30)
    assert answers == ["quota" if change == "free" else "admissions_paused"]
    assert disk.held(bench) == before


# ---- C01: a hold survives a remap ---------------------------------------------------------------


def test_a_hold_whose_place_moved_counts_in_every_pool_until_it_ends(
    disk: Disk, record_property: Say
) -> None:
    """Held on `a`, then the configuration says `direct` is on `b`. The row is not rewritten."""
    bench = disk.bench(disk.two_disks())
    disk.free(bench, 100, "direct")
    disk.second(bench)
    begun = bench.begin(disk.direct(60))
    rows = bench.rows("file_publication_reservations")
    swapped = {area: {"a": "b", "b": "a"}[pool] for area, pool in SPLIT_AREAS.items()}
    pools = disk.two_disks()
    sizes = {"a": pools["volumes"]["b"], "b": pools["volumes"]["a"]}
    moved = disk.bench({**pools, "areas": swapped, "volumes": sizes})
    assert _try(_begin(moved, "work", disk.work(42))) == "quota"
    assert _try(_begin(moved, "direct", disk.direct(41, "z"), 1)) == "quota"
    assert _try(_begin(moved, "work", disk.work(40))) == "admitted"
    assert bench.rows("file_publication_reservations", begun) == rows
    # Back to one pool for all: both holds count once, whatever pool they name.
    whole = disk.bench(disk.shared())
    disk.free(whole, 100)
    assert _try(_begin(whole, "direct", disk.direct(1, "z"), 1)) == "quota"
    record_property("held_units", json.dumps(disk.held(bench)))
    whole.ledger.cancel(CREATOR, begun)
    released = [whole.ledger.sweep(PRINCIPAL)["released"] for _ in range(3)]
    assert released == [len(rows), 0, 0]
    assert _try(_begin(whole, "direct", disk.direct(60, "z"), 1)) == "admitted"


def test_growth_after_a_remap_counts_what_the_item_already_holds(disk: Disk) -> None:
    bench = disk.bench(disk.shared())
    lease = _resizable(bench, disk, "p", 10)
    before = disk.held(bench)["shared"]
    moved = disk.bench(disk.two_disks())
    disk.free(moved, 100, "direct")
    disk.second(moved)
    size = int((100 - before) * 2) - 1
    with pytest.raises(PublicationRefusal, match="quota"):
        moved.ledger.resize(lease, "p", replaced_length=(size + 1) * disk.block)
    assert disk.held(bench) == {"shared": before}
    moved.ledger.resize(lease, "p", replaced_length=size * disk.block)
    assert disk.held(bench) == {"shared": before, "a": 100 - before}


def test_a_failed_admission_leaves_nothing_and_its_retry_is_whole(
    disk: Disk, monkeypatch: pytest.MonkeyPatch
) -> None:
    from my_pa.infrastructure.persistence.file_publications import SqlFilePublicationRepository

    bench = disk.bench(disk.shared())
    disk.free(bench, 100)
    real = SqlFilePublicationRepository.insert

    def failing(self: Any, *arguments: Any, **more: Any) -> None:
        real(self, *arguments, **more)
        raise RuntimeError("after every row was written")

    monkeypatch.setattr(SqlFilePublicationRepository, "insert", failing)
    for _ in range(2):
        with pytest.raises(RuntimeError):
            bench.begin(disk.direct(60))
    assert not any(bench.counts().values())
    monkeypatch.undo()
    begun = bench.begin(disk.direct(60))
    assert bench.begin(disk.direct(60)) == begun  # a replay holds nothing more
    assert disk.held(bench) == {"shared": 60}
    bench.ledger.cancel(CREATOR, begun)
    assert [bench.ledger.sweep(PRINCIPAL)["released"] for _ in range(3)] == [2, 0, 0]
    assert disk.held(bench) == {}
    assert _try(_begin(bench, "work", disk.work(60))) == "admitted"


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


def test_the_client_names_are_two(disk: Disk) -> None:
    """The two-client cases really use two scopes."""
    assert CREATOR.client_ref == LOCAL != SECOND.client_ref

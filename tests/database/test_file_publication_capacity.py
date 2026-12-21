"""All publication storage is one budget (BWFP WP2 R03, finding C01).

R02 let an operator split it by stating each volume's size. Two thin volumes of
different sizes over one allocator look exactly like two disks, so each took 60
of the same 100. The counterexample here is that case at the real `begin` and
`resize`, in separate processes with their own database sessions; the split it
asks for is still written down (`_split`) so the same cases run on R02.

Injected, through `Bench.disks`: how much is free, and in the split the second
device number and the two sizes. Real: the ledger, its locks, the processes, the
database, and block sizes. Rows are read after the commit on other connections.
File sizes are declared; nothing that large is written.
"""

# ruff: noqa: ANN401 - options and patched calls are of any type
from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, text

from my_pa.application.file_publication import (
    FilePublicationLedger,
    PublicationCreator,
    PublicationLease,
)
from my_pa.contracts.ports import FileWorkspaceUnavailableError
from my_pa.domain.files.publication import PublicationRefusal
from my_pa.domain.files.publication_ledger import PublicationLimits
from my_pa.infrastructure.persistence import file_publications as persistence
from tests.database.file_publication_harness import (
    CREATOR,
    LOCAL,
    PRINCIPAL,
    ROOMY,
    Bench,
    entry,
    key,
    request,
    spawn,
    storage_of,
)

pytestmark = pytest.mark.database

OTHER_CLIENT = "remote_client:gcrt_" + "b" * 40
SECOND = PublicationCreator(PRINCIPAL, OTHER_CLIENT)
PLENTY = 10**6
#: Far above what a case uses: these limits answer `quota` too, and here it must mean space.
LIMITS = {"lease_seconds": 600, "live_per_client": 100, "live_global": 100,
          "decisions_per_client": 1000, "decisions_global": 1000}  # fmt: skip
Say = Callable[[str, object], None]


class Disk:
    """Units of two blocks, so a declared file can weigh exactly what a case says."""

    def __init__(self, engine: Engine, base: Path) -> None:
        self.engine, self.base = engine, base
        self.block = Bench(engine, base).stores["direct"].storage_observation().block_size
        self.unit = 2 * self.block
        self.device = base.stat().st_dev

    def bench(self, pools: Mapping[str, Any] | None = None) -> Bench:
        limits = PublicationLimits(admitting=True, **LIMITS)
        return Bench(self.engine, self.base, pools=pools or self.shared(), limits=limits)

    def _file(self, name: str, blocks: int) -> dict[str, Any]:
        """A declared file whose stage and install hold `blocks` each."""
        return {**entry(name), "byte_length": (blocks - 1) * self.block}

    def direct(self, units: int, name: str = "x") -> list[dict[str, Any]]:
        return [self._file(name, units)]

    def work(self, units: int, name: str = "y") -> list[dict[str, Any]]:
        """Two files; each also holds one block for its approval request."""
        return [self._file(name + "1", units // 2), self._file(name + "2", units // 2 - 1)]

    def budget(self, units: int, inodes: int = PLENTY, *headroom: int) -> list[int]:
        spare, spare_inodes = headroom or (0, 0)
        return [units * self.unit, inodes, spare * self.unit, spare_inodes]

    def shared(self, units: int = 100, inodes: int = PLENTY, *headroom: int) -> dict[str, Any]:
        return {"budgets": {"shared": self.budget(units, inodes, *headroom)}}

    def free(self, bench: Bench, units: int, *names: str, inodes: int = PLENTY) -> None:
        said = {"free_bytes": units * self.unit, "free_inodes": inodes}
        bench.disks(**dict.fromkeys(names or ("direct", "work", "state"), said))

    def held(self, bench: Bench) -> float:
        rows = bench.rows("file_publication_reservations", where="closed_at IS NULL")
        return float(sum(row["reserved_bytes"] for row in rows)) / self.unit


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


def _resizable(bench: Bench, name: str, workspace: str = "direct") -> PublicationLease:
    """A claimed one-file publication; its resize then stands for an old file's size."""
    publication = bench.sealed([name], workspace=workspace, request_key=key(10 + ord(name[0])))
    lease = bench.claim(f"worker-{name}")
    assert lease.publication_id == publication
    return lease


def _whole(bench: Bench) -> None:
    """Every row belongs to a publication, and each has all of its own."""
    headers = {row["publication_id"] for row in bench.rows("file_publications")}
    for table in ("items", "parents", "reservations"):
        found = {row["publication_id"] for row in bench.rows(f"file_publication_{table}")}
        assert found <= headers
        assert table == "parents" or found == headers


# ---- the counterexample: one allocator seen as two unequal volumes ------------------------------


@dataclass
class Case:
    """Two demands that fit alone and not together, and the split that hid it."""

    disk: Disk
    pair: str
    place: str
    counted: str

    def __post_init__(self) -> None:
        self.bench = self.disk.bench()
        first, second = {"direct": ("direct", "direct"), "approval": ("work", "work"),
                         "both": ("direct", "work")}[self.place]  # fmt: skip
        acts = {"begin/begin": ("begin", "begin"), "resize/begin": ("resize", "begin"),
                "resize/resize": ("resize", "resize")}[self.pair]  # fmt: skip
        self.leases = {
            number: _resizable(self.bench, "pq"[number], space)
            for number, (act, space) in enumerate(zip(acts, (first, second), strict=True))
            if act == "resize"
        }
        self.before = self.held()
        # 60 and 60 of 100, whatever is held to start with; a resize adds one inode.
        self.demand = [1 if self.counted == "inodes" and act == "resize" else 60 for act in acts]
        self.limit = 100
        if self.counted == "inodes" and self.leases:
            self.limit = int(self.before) + max(self.demand)
        self.jobs = [
            (act, self._options(number, act, space))
            for number, (act, space) in enumerate(zip(acts, (first, second), strict=True))
        ]
        self._views()

    def _views(self) -> None:
        """What both candidates are told; only R02 reads devices and sizes."""
        unit, there = self.disk.unit, ("state",) if self.place == "approval" else ("work", "state")
        amount = {"free_bytes": self.limit * unit, "free_inodes": PLENTY}
        if self.counted == "inodes":
            amount = {"free_bytes": PLENTY * unit, "free_inodes": self.limit}
        self.views = {
            name: {
                **amount,
                "device": self.disk.device + (name in there),
                "total_bytes": (300 if name in there else 200) * unit,
            }
            for name in ("direct", "work", "state")
        }
        self.bench.disks(**self.views)

    def split(self) -> dict[str, Any]:
        """Budgets of their own for the two apparent volumes, sizes stated correctly."""
        whole = self.disk.budget(self.limit)
        if self.counted == "inodes":
            whole = self.disk.budget(PLENTY, self.limit)
        target = "a" if self.place == "approval" else "b"
        return {
            "budgets": {"a": whole, "b": whole},
            "areas": {"direct/target": "a", "direct/state": "a", "work/target": target,
                      "work/state": "b"},
            "volumes": {"a": 200 * self.disk.unit, "b": 300 * self.disk.unit},
        }  # fmt: skip

    def _options(self, number: int, act: str, space: str) -> dict[str, Any]:
        common = {
            "url": str(self.bench.engine.url.render_as_string(hide_password=False)),
            "base": str(self.bench.base),
            "limits": LIMITS,
        }
        if act == "resize":
            lease = self.leases[number]
            blocks = 1 if self.counted == "inodes" else 2 * 60
            return {**common, "publication": lease.publication_id, "worker": lease.worker,
                    "fence": lease.fence, "item": "pq"[number],
                    "replaced": (blocks - 1) * self.disk.block}  # fmt: skip
        if self.counted == "inodes":  # two inodes a file, and one more for an approval request
            names = [f"{number}n{each}" for each in range(30 if space == "direct" else 20)]
            entries = [entry(name) for name in names]
        else:
            entries = getattr(self.disk, space)(60, f"f{number}")
        sent = request(entries, workspace=space, request_key=key(number))
        return {**common, "client": (LOCAL, OTHER_CLIENT)[number], "request": sent}

    def held(self) -> float:
        """Everything open in the committed rows, whichever pool a row names."""
        if self.counted == "bytes":
            return self.disk.held(self.bench)
        rows = self.bench.rows("file_publication_reservations", where="closed_at IS NULL")
        return float(sum(row["reserved_inodes"] for row in rows))

    def reservations(self) -> list[list[Any]]:
        names = ("publication_id", "subject", "kind", "pool_id", "reserved_bytes",
                 "reserved_inodes", "state")  # fmt: skip
        rows = self.bench.rows("file_publication_reservations")
        return sorted([row[name] for name in names] for row in rows)

    def run(self, *numbers: int, pools: Mapping[str, Any] | None = None) -> list[Any]:
        """Each demand in its own process and session, all released at one instant."""
        start = time.time() + (4.0 if len(numbers) > 1 else 0)
        children = []
        for number in numbers:
            job, options = self.jobs[number]
            options = {**options, "pools": pools or self.split(), "start": start}
            children.append(spawn(job, options))
        answers = []
        for child in children:
            out, err = child.communicate(timeout=60)
            assert child.returncode == 0, err[-2000:]
            answers.append(json.loads(out))
        return answers

    def end(self, number: int, answer: Mapping[str, Any]) -> None:
        """Cancel what this demand was for, and let the sweep release it."""
        publication = str(answer.get("publication_id") or answer["resized"])
        creator = CREATOR if number == 0 or number in self.leases else SECOND
        self.bench.ledger.cancel(creator, publication)
        if number in self.leases:
            self.bench.ledger.refresh(self.leases[number])
        self.bench.ledger.sweep(PRINCIPAL)


@pytest.mark.parametrize("when", ["in turn", "at once"])
@pytest.mark.parametrize("counted", ["bytes", "inodes"])
@pytest.mark.parametrize("place", ["both", "approval", "direct"])
@pytest.mark.parametrize("pair", ["begin/begin", "resize/begin", "resize/resize"])
def test_a_split_over_one_allocator_never_passes_what_it_has(
    disk: Disk, pair: str, place: str, counted: str, when: str, record_property: Say
) -> None:
    case = Case(disk, pair, place, counted)
    start = case.reservations()
    totals = [case.held()]
    if when == "in turn":
        answers = []
        for number in (0, 1):
            answers += case.run(number)
            totals.append(case.held())
    else:
        done = threading.Event()

        def watch() -> None:
            while not done.wait(0.002):
                totals.append(case.held())

        reader = threading.Thread(target=watch)
        reader.start()
        try:
            answers = case.run(0, 1)
        finally:
            done.set()
            reader.join()
        totals.append(case.held())
    after, rows = case.held(), case.reservations()
    record_property(
        "readback",
        json.dumps(
            {
                "injected": case.views,
                "unit_bytes": disk.unit,
                "block_bytes_measured": disk.block,
                "limit": case.limit,
                "demands": case.demand,
                "answers": [answer.get("error", "admitted") for answer in answers],
                "held": {"before": case.before, "after": after, "most_seen": max(totals)},
                "left": case.limit - after,
                "reservations_before": start,
                "reservations_after": rows,
            }
        ),
    )
    assert max(totals) <= case.limit
    refused = [number for number, answer in enumerate(answers) if "error" in answer]
    assert [answers[number]["error"] for number in refused] == ["quota"]
    lost, won = refused[0], 1 - refused[0]
    assert after == case.before + case.demand[won]
    _whole(case.bench)
    if lost in case.leases:  # nothing of the refused increase was kept
        mine = case.leases[lost].publication_id
        assert [row for row in rows if row[0] == mine] == [row for row in start if row[0] == mine]
    else:
        headers = case.bench.rows("file_publications")
        assert len(headers) == len(case.leases) + (won not in case.leases)
    # The winner ends; the refused demand then goes through, and all of it is released once.
    case.end(won, answers[won])
    (again,) = case.run(lost)
    assert "error" not in again
    assert case.held() <= case.limit
    case.end(lost, again)
    for lease in case.leases.values():
        case.bench.ledger.sweep(lease.principal_id)
    assert case.held() == 0
    closed = case.bench.rows("file_publication_reservations")
    assert {row["state"] for row in closed} == {"released"}
    assert case.bench.ledger.sweep(PRINCIPAL) == {"expired": 0, "released": 0}
    assert case.bench.rows("file_publication_reservations") == closed
    record_property("cleanup", json.dumps({"held": 0, "released_rows": len(closed)}))


# ---- nothing said about the disks makes a second budget -----------------------------------------


@pytest.mark.parametrize("said", ["no sizes", "wrong sizes", "equal sizes", "one device", "gone"])
def test_any_split_that_is_asked_for_shares_one_budget(disk: Disk, said: str) -> None:
    case = Case(disk, "begin/begin", "both", "bytes")
    split = case.split()
    if said == "no sizes":
        del split["volumes"]
    elif said == "wrong sizes":
        split["volumes"] = {"a": 1, "b": 2}
    elif said == "equal sizes":
        split["volumes"] = dict.fromkeys("ab", 300 * disk.unit)
        case.bench.disks(direct={"total_bytes": 300 * disk.unit})
    elif said == "one device":
        case.bench.disks(work={"device": disk.device}, state={"device": disk.device})
    else:
        split["areas"]["gone/target"] = "a"
    bench = disk.bench(split)
    assert _try(_begin(bench, "direct", disk.direct(60))) == "admitted"
    assert _try(_begin(bench, "work", disk.work(60))) == "quota"
    assert _try(_begin(bench, "work", disk.work(40))) == "admitted"
    assert disk.held(bench) == 100


@pytest.mark.parametrize("low", ["direct", "work", "state"])
@pytest.mark.parametrize("act", ["begin", "resize"])
def test_the_lowest_free_space_anywhere_binds_everyone(disk: Disk, act: str, low: str) -> None:
    """Any area may be the honest view of the disk the others only claim to have."""
    bench = disk.bench(disk.shared(1000))
    lease = _resizable(bench, "p") if act == "resize" else None
    before = disk.held(bench)
    disk.free(bench, 900)
    disk.free(bench, 60, low)

    def ask(units: int) -> str:
        if lease is None:
            return _try(_begin(bench, "direct", disk.direct(units)))
        size = (2 * units - 1) * disk.block
        return _try(lambda: bench.ledger.resize(lease, "p", replaced_length=size))

    room = 60 - int(before)
    assert ask(room + 1) == "quota"
    assert disk.held(bench) == before
    assert ask(room) == "admitted"
    assert disk.held(bench) == 60


@pytest.mark.parametrize("act", ["begin", "resize"])
def test_the_tightest_budget_and_headroom_bind_the_whole(disk: Disk, act: str) -> None:
    """Budgets that once were for two volumes do not add up: 80 at most, and 50 left free."""
    split = {"budgets": {"a": disk.budget(80), "b": disk.budget(500, 90, 50, 10)}}
    bench = disk.bench(split)
    lease = _resizable(disk.bench(), "p") if act == "resize" else None
    held = disk.held(bench)

    def ask(units: int, number: int = 1) -> str:
        if lease is None:
            return _try(_begin(bench, "direct", disk.direct(units), number))
        size = (2 * units - 1) * disk.block
        return _try(lambda: bench.ledger.resize(lease, "p", replaced_length=size))

    most = 80 - int(held)
    rows = len(bench.rows("file_publication_reservations", where="closed_at IS NULL"))
    disk.free(bench, 1000)
    assert ask(most + 1) == "quota"  # over the budget
    disk.free(bench, 129)
    assert ask(most) == "quota"  # into the headroom
    disk.free(bench, 130, inodes=rows + (2 if lease is None else 1) + 9)
    assert ask(most) == "quota"  # one inode into its headroom
    assert disk.held(bench) == held
    disk.free(bench, 130, inodes=rows + (2 if lease is None else 1) + 10)
    assert ask(most) == "admitted"
    assert disk.held(bench) == 80


# ---- observations that cannot be used, or changed -----------------------------------------------


@pytest.mark.parametrize("lost", ["direct", "work", "state"])
def test_an_area_that_cannot_be_read_stops_every_increase(disk: Disk, lost: str) -> None:
    bench = disk.bench()
    lease = _resizable(bench, "p")
    before = bench.rows("file_publication_reservations")
    bench.disks(**{lost: {"missing": True}})
    # The admission only: what a begin reads of its own destination is asked before it.
    assert _try(_begin(bench, "direct", disk.direct(1))) == "unavailable"
    assert _try(lambda: bench.ledger.resize(lease, "p", replaced_length=1)) == "unavailable"
    assert bench.rows("file_publication_reservations") == before
    assert bench.counts()["publications"] == 1
    bench.disks(**{lost: {"missing": False}})
    assert _try(_begin(bench, "direct", disk.direct(1))) == "admitted"
    assert _try(lambda: bench.ledger.resize(lease, "p", replaced_length=1)) == "admitted"


@pytest.mark.parametrize("filled", ["direct", "state"])
@pytest.mark.parametrize("act", ["begin", "resize"])
def test_space_that_went_while_a_request_waited_is_read_again(
    disk: Disk, act: str, filled: str
) -> None:
    """Another session holds the admission lock while one area fills up."""
    bench = disk.bench()
    disk.free(bench, 100)
    run = _begin(bench, "direct", disk.direct(60), 1)
    if act == "resize":
        lease = _resizable(bench, "p")
        size = (2 * 60 - 1) * disk.block

        def run() -> object:
            return bench.ledger.resize(lease, "p", replaced_length=size)

    before = bench.rows("file_publication_reservations")
    answers: list[str] = []
    worker = threading.Thread(target=lambda: answers.append(_try(run)))
    with bench.engine.connect() as holder:
        holder.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": persistence._ADMISSION_LOCK})
        worker.start()
        waiting = "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
        while not bench.scalar(waiting):
            worker.join(0.02)
            assert worker.is_alive(), answers
        disk.free(bench, 59, filled)
        holder.rollback()
    worker.join(30)
    assert answers == ["quota"]
    assert bench.rows("file_publication_reservations") == before


# ---- what is already held -----------------------------------------------------------------------


def test_two_services_that_each_know_one_workspace_share_what_is_held(disk: Disk) -> None:
    bench = disk.bench()
    disk.free(bench, 100)

    def alone(number: int) -> FilePublicationLedger:
        return FilePublicationLedger(
            workspaces=[bench.spaces[number]],
            unit_of_work=bench.unit_of_work,
            **storage_of(disk.shared(), ROOMY),
            limits=PublicationLimits(admitting=True, **LIMITS),
            clock=bench.now,
        )

    sent = request(disk.work(60), workspace="work", request_key=key(1))
    assert _try(lambda: alone(0).begin(CREATOR, request(disk.direct(60)))) == "admitted"
    assert _try(lambda: alone(1).begin(SECOND, sent)) == "quota"
    assert disk.held(bench) == 60


def test_a_hold_charged_to_another_pool_counts_once_until_it_ends(
    disk: Disk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row from a configuration that split, or of a workspace that is gone."""
    bench = disk.bench()
    disk.free(bench, 100)
    monkeypatch.setattr(persistence, "_POOL", "elsewhere")
    lease = _resizable(bench, "p")
    old = bench.begin(disk.direct(40, "old"))
    monkeypatch.undo()
    base = disk.held(bench) - 40
    rows = bench.rows("file_publication_reservations")
    assert {row["pool_id"] for row in rows} == {"elsewhere"}
    room = 60 - int(base)
    assert _try(_begin(bench, "direct", disk.direct(room + 1, "z"), 1)) == "quota"
    size = (2 * room - 1) * disk.block
    bench.ledger.resize(lease, "p", replaced_length=size)
    assert disk.held(bench) == 100
    bench.ledger.resize(lease, "p", replaced_length=size)  # its own hold is not a new demand
    assert _try(_begin(bench, "direct", disk.direct(1, "z"), 1)) == "quota"
    assert bench.rows("file_publication_reservations", old) == [
        row for row in rows if row["publication_id"] == old
    ]
    bench.ledger.cancel(CREATOR, old)
    assert [bench.ledger.sweep(PRINCIPAL)["released"] for _ in range(3)] == [2, 0, 0]
    assert disk.held(bench) == 60
    assert _try(_begin(bench, "direct", disk.direct(40, "z"), 1)) == "admitted"


def test_a_failed_admission_leaves_nothing_and_its_retry_is_whole(
    disk: Disk, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = persistence.SqlFilePublicationRepository
    bench = disk.bench()
    disk.free(bench, 100)
    real = repository.insert

    def failing(self: Any, *arguments: Any, **more: Any) -> None:
        real(self, *arguments, **more)
        raise RuntimeError("after every row was written")

    monkeypatch.setattr(repository, "insert", failing)
    for _ in range(2):
        with pytest.raises(RuntimeError):
            bench.begin(disk.direct(60))
    assert not any(bench.counts().values())
    monkeypatch.undo()
    begun = bench.begin(disk.direct(60))
    assert bench.begin(disk.direct(60)) == begun  # a replay holds nothing more
    assert disk.held(bench) == 60
    bench.ledger.cancel(CREATOR, begun)
    assert [bench.ledger.sweep(PRINCIPAL)["released"] for _ in range(3)] == [2, 0, 0]
    assert disk.held(bench) == 0
    assert _try(_begin(bench, "work", disk.work(60))) == "admitted"


def test_a_failed_increase_leaves_what_was_held_and_its_retry_is_whole(
    disk: Disk, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = persistence.SqlFilePublicationRepository
    bench = disk.bench()
    lease = _resizable(bench, "p", "work")
    disk.free(bench, 100)
    before, held = bench.rows("file_publication_reservations"), disk.held(bench)
    real = repository.grow_reservation

    def failing(self: Any, *arguments: Any) -> None:
        real(self, *arguments)
        raise RuntimeError("after a row grew")

    size = (2 * 60 - 1) * disk.block
    monkeypatch.setattr(repository, "grow_reservation", failing)
    with pytest.raises(RuntimeError):
        bench.ledger.resize(lease, "p", replaced_length=size)
    assert bench.rows("file_publication_reservations") == before
    monkeypatch.undo()
    for _ in range(2):  # and the same need again adds nothing
        bench.ledger.resize(lease, "p", replaced_length=size)
        assert disk.held(bench) == held + 60

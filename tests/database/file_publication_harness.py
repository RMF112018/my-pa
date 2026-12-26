"""One disposable ledger over a real database and real stores, and its child processes (BWFP WP2).

`Bench` composes the unregistered service with the real SQL unit of work, the
real filesystem store and, for an approval workspace, the real operator. Its
`apply_*` methods are the **scoped adapter** for the worker that does not exist
yet (WP4, WP5): they make exactly the ledger, store and operator calls a worker
would, and nothing below them is replaced.

`python -m tests.database.file_publication_harness <job> <json>` runs one job in
its own process and prints its result, for the simultaneous and killed cases.
"""

# ruff: noqa: ANN401 - rows, options and patched calls are of any type
from __future__ import annotations

import errno
import hashlib
import json
import os
import secrets
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, create_engine, text

from my_pa.application.file_publication import (
    AttemptStart,
    FilePublicationLedger,
    ObservedInstall,
    PublicationCreator,
    PublicationLease,
    StalePublicationLease,
)
from my_pa.application.file_publication_approval import (
    FilePublicationRequester,
    PublicationApprovals,
)
from my_pa.application.file_publication_worker import FilePublicationWorker
from my_pa.application.file_workspace import ComposedFileWorkspace, pending_binding
from my_pa.application.file_workspace_approval import FileApprovalOperator
from my_pa.contracts.ports import FileWorkspaceUnavailableError
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.files.publication import (
    ExternalChangeDisplaced,
    PublicationRefusal,
    StrategyRefusal,
    UncertainInstall,
    attempt_preimage_id,
)
from my_pa.domain.files.publication_ledger import (
    AttemptOutcome,
    PoolBudget,
    PublicationLimits,
    StorageObservation,
)
from my_pa.domain.files.workspaces import WriteMode
from my_pa.infrastructure.file_workspace import store as store_module
from my_pa.infrastructure.file_workspace.pending import FilesystemPendingChanges
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.persistence.audit import SqlAlchemyAuditSink
from my_pa.infrastructure.persistence.unit_of_work import SqlAlchemyUnitOfWork

T0 = 1798000000
PRINCIPAL = "prn_filepublication01"
OTHER_PRINCIPAL = "prn_filepublication02"
LOCAL = "local_principal:gcrt_" + "a" * 40
CREATOR = PublicationCreator(PRINCIPAL, LOCAL)
GIB = 1024**3
ROOMY = PoolBudget(bytes=100 * GIB, inodes=100_000, headroom_bytes=0, headroom_inodes=0)
ROOT = Path(__file__).resolve().parents[2]


def key(number: int = 0, at: int = T0) -> str:
    return f"fpk1_{at}_{number:032x}"


def body(name: str, length: int = 64) -> bytes:
    seed = hashlib.sha256(name.encode()).hexdigest().encode()
    return (seed * (length // len(seed) + 1))[:length]


def entry(
    path: str, content: bytes | None = None, *, item: str | None = None, **more: Any
) -> dict[str, Any]:
    content = body(path) if content is None else content
    return {
        "item_id": item or path.replace("/", "."),
        "relative_path": path,
        "byte_length": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
        "intent": "create",
        **more,
    }


def request(
    entries: Sequence[Mapping[str, Any]],
    *,
    request_key: str | None = None,
    workspace: str = "direct",
    root: str = "",
) -> dict[str, Any]:
    return {
        "workspace_id": workspace,
        "destination_root": root,
        "schema_version": 1,
        "request_key": request_key or key(),
        "entries": list(entries),
    }


class Bench:
    def __init__(
        self,
        engine: Engine,
        base: Path,
        *,
        budget: PoolBudget = ROOMY,
        pools: Mapping[str, Any] | None = None,
        limits: PublicationLimits | None = None,
        at: int = T0,
    ) -> None:
        self.engine, self.base = engine, base
        self.at = at
        self.roots = {name: base / name for name in ("direct", "work", "state")}
        for directory in self.roots.values():
            directory.mkdir(parents=True, exist_ok=True)
        self.stores = {
            name: FilesystemFileWorkspaceStore(root, disk_reserve_bytes=0)
            for name, root in self.roots.items()
        }
        self.pending = FilesystemPendingChanges(self.roots["state"])
        self.spaces = (
            ComposedFileWorkspace(workspace_id="direct", store=self.stores["direct"]),
            ComposedFileWorkspace(
                workspace_id="work",
                store=FilesystemFileWorkspaceStore(
                    self.roots["work"],
                    disk_reserve_bytes=0,
                    require_read_only_mount=True,
                    read_only_probe=lambda _descriptor: True,
                ),
                write_mode=WriteMode.APPROVAL,
                staging=self.stores["state"],
                pending=self.pending,
            ),
        )
        for name, store in (*self.stores.items(), ("work", self.spaces[1].store)):
            self._overlay(name, store)
        audit = SqlAlchemyAuditSink(engine)
        self.unit_of_work: Callable[[], SqlAlchemyUnitOfWork] = lambda: SqlAlchemyUnitOfWork(
            engine, audit=audit
        )
        self.ledger = FilePublicationLedger(
            workspaces=self.spaces,
            unit_of_work=self.unit_of_work,
            **storage_of(pools, budget),
            limits=limits or PublicationLimits(admitting=True),
            clock=self.now,
        )
        self.operator = FileApprovalOperator(
            workspaces=self.spaces,
            unit_of_work=self.unit_of_work,
            standing=None,
            remote_writes_enabled=True,
            apply_stores={"work": self.stores["work"]},
            clock=self.now,
            publications=PublicationApprovals(
                ledger=self.ledger, principal_id=PRINCIPAL, clock=self.now
            ),
        )

    # ---- the disks: read for real, then what a case says is different ------------------------

    def disks(self, **changes: Mapping[str, Any]) -> None:
        """Say what the areas named report from now on, here and in child processes.

        Only these fields are injected; the rest is the real `statvfs` answer.
        """
        path = self.base / "disks.json"
        held = json.loads(path.read_text()) if path.exists() else {}
        for name, values in changes.items():
            held[name] = {**held.get(name, {}), **values}
        fresh = self.base / "disks.new"
        fresh.write_text(json.dumps(held))
        fresh.replace(path)  # whole or not at all: another process may be reading

    def _overlay(self, name: str, store: Any) -> None:
        real, path = store.storage_observation, self.base / "disks.json"
        known = {field.name for field in fields(StorageObservation)}

        def observed() -> StorageObservation:
            said = json.loads(path.read_text()).get(name, {}) if path.exists() else {}
            if said.get("missing"):
                raise FileWorkspaceUnavailableError
            return replace(real(), **{key: value for key, value in said.items() if key in known})

        store.storage_observation = observed

    def now(self) -> datetime:
        return datetime.fromtimestamp(self.at, UTC)

    # ---- the ledger, step by step ------------------------------------------------------

    def begin(self, entries: Sequence[Mapping[str, Any]], **more: Any) -> str:
        answer = self.ledger.begin(CREATOR, request(entries, **more))
        return str(answer["publication_id"])

    def stage(self, publication_id: str, contents: Mapping[str, bytes]) -> list[dict[str, Any]]:
        return self.ledger.stage(
            CREATOR,
            publication_id,
            self.manifest(publication_id),
            [
                {
                    "item_id": item,
                    "issuance_id": f"text-{item}"[:64],
                    "expected_generation": 0,
                    "text": content.decode(),
                }
                for item, content in contents.items()
            ],
        )

    def manifest(self, publication_id: str) -> str:
        return str(
            self.scalar(
                "SELECT manifest_sha256 FROM knowledge.file_publications WHERE publication_id = :p",
                p=publication_id,
            )
        )

    def sealed(self, paths: Sequence[str], **more: Any) -> str:
        """Begin, stage as text and finalize `paths`, each holding `body(path)`."""
        entries = [entry(path) for path in paths]
        publication_id = self.begin(entries, **more)
        answers = self.stage(
            publication_id,
            {str(each["item_id"]): body(path) for each, path in zip(entries, paths, strict=True)},
        )
        assert {answer["disposition"] for answer in answers} == {"STAGED"}
        done = self.ledger.finalize(CREATOR, publication_id, self.manifest(publication_id))
        assert done == {"state": "SEALED", "joined": False}
        return publication_id

    def claim(self, worker: str = "worker-1") -> PublicationLease:
        lease = self.ledger.claim(PRINCIPAL, worker)
        assert lease is not None
        return lease

    # ---- the adapter for the missing worker ----------------------------------------------

    def item(self, publication_id: str, item_id: str) -> dict[str, Any]:
        (row,) = self.rows("file_publication_items", publication_id, "item_id = :i", i=item_id)
        return row

    def install(self, lease: PublicationLease, item_id: str, start: AttemptStart) -> str:
        """A direct apply: the real store call, and the ledger outcome it proves."""
        item = self.item(lease.publication_id, item_id)
        store = self.stores["direct"]
        length, sha256, staged = store.upload_digest(item["staged_upload_id"])
        assert start.attempt_id is not None
        try:
            done = store.publish_upload(
                item["staged_upload_id"],
                item["relative_path"],
                length=length,
                sha256=sha256,
                expected_version=item["expected_version"],
                preimage_version_id=None
                if item["expected_version"] is None
                else attempt_preimage_id(start.attempt_id),
                staged_version=staged,
                publication=start.binding,
            )
        except (FilesRefusal, StrategyRefusal) as refusal:
            return self.ledger.settle_attempt(
                lease, start.attempt_id, AttemptOutcome.REFUSED, reason=refusal.code
            )
        except ExternalChangeDisplaced as displaced:
            return self.ledger.settle_attempt(
                lease, start.attempt_id, AttemptOutcome.UNVERIFIED, reason=displaced.code
            )
        except UncertainInstall:
            return self.ledger.settle_attempt(lease, start.attempt_id, AttemptOutcome.UNVERIFIED)
        return self.ledger.settle_attempt(
            lease,
            start.attempt_id,
            AttemptOutcome.VERIFIED,
            observed=ObservedInstall(done.entry.version, length, sha256, self.now()),
        )

    def apply_direct(self, lease: PublicationLease, item_id: str) -> str:
        start = self.ledger.start_attempt(lease, item_id)
        if start.attempt_id is None:
            return self.ledger.refresh(lease) if self.leased(lease) else "settled"
        return self.install(lease, item_id, start)

    def leased(self, lease: PublicationLease) -> bool:
        owner = self.scalar(
            "SELECT lease_owner FROM knowledge.file_publications WHERE publication_id = :p",
            p=lease.publication_id,
        )
        return owner is not None

    def apply_directory(self, lease: PublicationLease, path: str) -> str:
        store = self.stores["direct"]
        outcome = "reused"
        try:
            store.stat(path)
        except FilesRefusal:
            store.mkdir(path, parents=False)
            outcome = "created"
        return self.ledger.settle_parent(lease, path, outcome)

    def worker(self, name: str = "worker-1", **more: Any) -> FilePublicationWorker:
        """The real one (WP4), over this bench's ledger and roots."""
        options = {"standing": None, "remote_writes_enabled": True, **more}
        return FilePublicationWorker(
            name=name, ledger=self.ledger, workspaces=self.spaces, clock=self.now, **options
        )

    def requester(self, name: str = "requester", **more: Any) -> FilePublicationRequester:
        """The real one (WP5): asks for every approval a sealed set needs."""
        options = {"ttl": timedelta(seconds=900), **more}
        return FilePublicationRequester(
            name=name,
            ledger=self.ledger,
            workspaces=self.spaces,
            unit_of_work=self.unit_of_work,
            clock=self.now,
            **options,
        )

    def request_approval(self, publication_id: str, item_id: str) -> str:
        """The change the requester makes for one file, with those of the whole set."""
        self.requester().run_once(PRINCIPAL)
        return str(self.item(publication_id, item_id)["pending_change_id"])

    def approve(self, change_id: str) -> dict[str, Any]:
        """The real operator, by the digest of the change as it is recorded now."""
        change = self.pending.get(change_id)
        assert change is not None
        return self.operator.approve("work", change_id, pending_binding(change))

    # ---- independent looks at the rows and the disk ------------------------------------------

    def scalar(self, statement: str, **values: Any) -> Any:
        with self.engine.connect() as connection:
            return connection.execute(text(statement), values).scalar_one_or_none()

    def rows(
        self, table: str, publication_id: str | None = None, where: str = "true", **values: Any
    ) -> list[dict[str, Any]]:
        scope = "true" if publication_id is None else "publication_id = :p"
        statement = f"SELECT * FROM knowledge.{table} WHERE {scope} AND {where}"  # noqa: S608
        with self.engine.connect() as connection:
            found = connection.execute(text(statement), {"p": publication_id, **values})
            return [dict(row) for row in found.mappings()]

    def counts(self) -> dict[str, int]:
        names = ("publications", "publication_items", "publication_parents",
                 "publication_issuances", "publication_attempts", "publication_outbox",
                 "publication_reservations")  # fmt: skip
        return {
            name: int(self.scalar(f"SELECT count(*) FROM knowledge.file_{name}"))  # noqa: S608
            for name in names
        }

    def space(self, publication_id: str | None = None) -> dict[str, tuple[int, int]]:
        """Bytes and rows by reservation state."""
        found: dict[str, tuple[int, int]] = {}
        for row in self.rows("file_publication_reservations", publication_id):
            size, rows = found.get(row["state"], (0, 0))
            found[row["state"]] = (size + row["reserved_bytes"], rows + 1)
        return found

    def staged(self, area: str = "direct") -> list[str]:
        directory = self.roots[area] / ".my-pa" / "staging"
        return sorted(path.name for path in directory.iterdir()) if directory.exists() else []


# ---- other processes ----------------------------------------------------------------------


def _wait(until: float) -> None:
    while time.time() < until:
        time.sleep(0.0005)


def _budget(options: Mapping[str, Any]) -> PoolBudget:
    return PoolBudget(**options["budget"]) if "budget" in options else ROOMY


def _limits(options: Mapping[str, Any]) -> PublicationLimits:
    return PublicationLimits(admitting=True, **options.get("limits", {}))


def storage_of(said: Mapping[str, Any] | None, budget: PoolBudget) -> dict[str, Any]:
    """The ledger's storage settings from plain JSON: named budgets, in `PoolBudget`'s order.

    A case may also say `areas` and `volumes`, the split an earlier candidate
    accepted. Nothing takes them any more; they are here so the same cases can
    run on that candidate.
    """
    if said is None:
        return {"budgets": [budget]}
    return {"budgets": [PoolBudget(*each) for each in said["budgets"].values()]}


def _die_after_commit() -> None:
    """Exit as the next transaction has committed, before anyone hears of it."""
    original = SqlAlchemyUnitOfWork.__exit__

    def exits(self: SqlAlchemyUnitOfWork, *arguments: Any) -> Any:
        original(self, *arguments)
        os._exit(9)

    SqlAlchemyUnitOfWork.__exit__ = exits  # type: ignore[method-assign]


def _die_before_commit() -> None:
    def exits(self: SqlAlchemyUnitOfWork, *_arguments: Any) -> Any:
        os._exit(9)

    SqlAlchemyUnitOfWork.__exit__ = exits  # type: ignore[method-assign]


def _die_in_the_gap() -> None:
    """End this process between the two renames of a volume that exchanges no names."""
    real = store_module._rename_at

    def renamed(flag: int, source: int, name: str, target: int, target_name: str) -> None:
        if flag == store_module._EXCHANGE:
            raise OSError(errno.EINVAL, os.strerror(errno.EINVAL))
        real(flag, source, name, target, target_name)
        if target_name.endswith(".out") and ".probe" not in target_name:
            os._exit(9)

    store_module._rename_at = renamed


def run_job(job: str, options: dict[str, Any]) -> Any:
    engine = create_engine(
        options["url"],
        pool_size=1,
        connect_args={"application_name": options.get("session", "publication-job")},
    )
    bench = Bench(
        engine,
        Path(options["base"]),
        budget=_budget(options),
        pools=options.get("pools"),
        limits=_limits(options),
        at=options.get("at", T0),
    )
    if options.get("die") == "before" and job != "finalize":
        _die_before_commit()
    if options.get("die") == "after" and job == "cancel":
        _die_after_commit()
    _wait(options.get("start", 0))
    try:
        if job == "begin":
            creator = PublicationCreator(PRINCIPAL, options.get("client", LOCAL))
            return bench.ledger.begin(creator, options["request"])
        if job == "resize":
            held = PublicationLease(
                PRINCIPAL, options["publication"], options["worker"], options["fence"], bench.now()
            )
            bench.ledger.resize(held, options["item"], replaced_length=options["replaced"])
            return {"resized": options["publication"]}
        if job == "cancel":
            return bench.ledger.cancel(CREATOR, options["publication"])
        if job == "settle_parent":
            held = PublicationLease(
                PRINCIPAL, options["publication"], options["worker"], options["fence"], bench.now()
            )
            return bench.ledger.settle_parent(held, options["path"], options["outcome"])
        if job == "stage":
            return bench.ledger.stage(
                CREATOR, options["publication"], options["manifest"], options["items"]
            )
        if job == "claim":
            lease = bench.ledger.claim(PRINCIPAL, options["worker"])
            return None if lease is None else {"p": lease.publication_id, "fence": lease.fence}
        if job == "sweep":
            return bench.ledger.sweep(PRINCIPAL)
        if job == "finalize":
            # Armed while the bytes are read, between the reading and the sealing
            # transaction: `with` looks `__exit__` up as it is entered.
            read = bench.ledger._staged_version

            def staged_version(*arguments: Any) -> str | None:
                if options.get("die") == "after":
                    _die_after_commit()
                elif options.get("die") == "before":
                    _die_before_commit()
                return read(*arguments)

            bench.ledger._staged_version = staged_version  # type: ignore[method-assign]
            return bench.ledger.finalize(CREATOR, options["publication"], options["manifest"])
        if job == "work":
            # Dies as it is about to do what `point` names.
            if options["point"] == "gap":
                _die_in_the_gap()
            elif options["point"] == "receipt":
                settle_work = bench.ledger.settle_attempt

                def settled(*arguments: Any, **more: Any) -> str:
                    _die_before_commit()
                    return settle_work(*arguments, **more)

                bench.ledger.settle_attempt = settled  # type: ignore[method-assign]
            else:
                real_unlink = os.unlink

                def unlinked(name: Any, **more: Any) -> None:
                    if str(name).endswith(".publication"):
                        os._exit(9)  # installed, and still named in staging
                    real_unlink(name, **more)

                os.unlink = unlinked  # type: ignore[assignment]
            return bench.worker(options["worker"]).run_once(PRINCIPAL)
        if job == "approve":
            _die_in_approval(bench, options["point"])
            return bench.approve(options["change"])
        if job == "apply":
            lease = bench.claim(options["worker"])
            start = bench.ledger.start_attempt(lease, options["item"])
            point = options["point"]
            if point == "after-journal":
                os._exit(9)
            if point == "before-link":
                os.link = lambda *_a, **_k: os._exit(9)  # type: ignore[assignment]
            if point == "after-link":
                real = os.link

                def linked(*arguments: Any, **more: Any) -> None:
                    real(*arguments, **more)
                    os._exit(9)

                os.link = linked
            if point == "before-receipt-commit":
                _die_after = bench.ledger.settle_attempt

                def settle(*arguments: Any, **more: Any) -> str:
                    _die_before_commit()
                    return _die_after(*arguments, **more)

                bench.ledger.settle_attempt = settle  # type: ignore[method-assign]
            if point == "after-receipt-commit":
                keep = bench.ledger.settle_attempt

                def settle_then_die(*arguments: Any, **more: Any) -> str:
                    _die_after_commit()
                    return keep(*arguments, **more)

                bench.ledger.settle_attempt = settle_then_die  # type: ignore[method-assign]
            return bench.install(lease, options["item"], start)
    except PublicationRefusal as refusal:
        return {"error": refusal.code}
    except StalePublicationLease:
        return {"error": "stale"}
    raise ValueError(job)


def _die_in_approval(bench: Bench, point: str) -> None:
    """Make this process end as the operator reaches `point`."""

    def at(owner: Any, name: str, *, after: bool = False, when: Any = None) -> None:
        real = getattr(owner, name)

        def reached(*arguments: Any, **more: Any) -> Any:
            here = when is None or when(*arguments, **more)
            if here and not after:
                os._exit(9)
            answer = real(*arguments, **more)
            if here:
                os._exit(9)
            return answer

        setattr(owner, name, reached)

    apply = bench.stores["work"]
    if point == "journalled":  # no byte of the copy is written
        at(apply, "begin_upload")
    elif point == "copied":  # the copy is whole; its token is not recorded
        at(apply, "upload_digest", after=True)
    elif point == "recorded":  # its token is; the target is untouched
        at(apply, "publish_upload")
    elif point == "linked":  # the copy has its second name
        at(os, "link", after=True)
    elif point == "kept":  # so has the old file
        at(os, "link", after=True, when=lambda _from, to, **_more: str(to).startswith("fwver_"))
    elif point == "gap":  # the old file is out of its path, the new one not yet in
        _die_in_the_gap()
    elif point == "installed":  # the ledger does not know
        at(apply, "publish_upload", after=True)
    elif point == "settled":  # the ledger knows, the record does not
        at(bench.ledger, "settle_attempt", after=True)
    elif point == "ledger-approved-directory":  # the record still says pending
        at(bench.ledger, "approve_parent", after=True)
    elif point == "approved-directory":
        at(apply, "mkdir")
    elif point == "made":
        at(apply, "mkdir", after=True)
    elif point == "settled-directory":
        at(bench.ledger, "settle_parent", after=True)
    else:
        raise ValueError(point)


def spawn(job: str, options: Mapping[str, Any]) -> subprocess.Popen[str]:
    environment = {**os.environ, "PYTHONPATH": f"{ROOT / 'src'}{os.pathsep}{ROOT}"}
    return subprocess.Popen(  # noqa: S603 - this module, this interpreter
        [sys.executable, "-m", __name__, job, json.dumps(options)],
        cwd=ROOT,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def together(job: str, each: Sequence[Mapping[str, Any]]) -> list[Any]:
    """Run one job per option set in its own process, all released at one instant."""
    start = time.time() + 4.0
    children = [spawn(job, {**options, "start": start}) for options in each]
    results = []
    for child in children:
        out, err = child.communicate(timeout=60)
        assert child.returncode == 0, err[-2000:]
        results.append(json.loads(out))
    return results


def killed(job: str, options: Mapping[str, Any]) -> None:
    """Run a job that dies, and return once the server has ended its session too.

    The server notices a dead client a moment later, and until then holds the
    row locks of its open transaction, which `claim` skips: it would find nothing.
    """
    session = f"killed-{secrets.token_hex(8)}"
    child = spawn(job, {**options, "session": session})
    _out, err = child.communicate(timeout=60)
    assert child.returncode == 9, (child.returncode, err[-2000:])
    engine = create_engine(options["url"], isolation_level="AUTOCOMMIT")
    alive = text("SELECT count(*) FROM pg_stat_activity WHERE application_name = :session")
    try:
        with engine.connect() as connection:
            deadline = time.monotonic() + 30
            while connection.execute(alive, {"session": session}).scalar_one():
                assert time.monotonic() < deadline, "the dead job's session never ended"
                time.sleep(0.01)
    finally:
        engine.dispose()


if __name__ == "__main__":
    # The parent's module name, so patched classes are the ones the jobs use.
    print(json.dumps(run_job(sys.argv[1], json.loads(sys.argv[2])), default=str))

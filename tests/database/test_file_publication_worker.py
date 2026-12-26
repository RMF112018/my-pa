"""BWFP WP4: the worker applies a sealed publication, and takes over from a dead one."""

from __future__ import annotations

import errno
import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine

from my_pa.application.file_publication import (
    FilePublicationLedger,
    PublicationCreator,
    PublicationLease,
    StalePublicationLease,
)
from my_pa.contracts.ports import FileWorkspaceBusyError, FileWorkspaceUnavailableError
from my_pa.domain.files.publication import attempt_preimage_id, displaced_version_id
from my_pa.domain.identity.operation import Capability
from my_pa.domain.identity.purpose import Purpose
from tests.database.file_publication_harness import (
    CREATOR,
    LOCAL,
    OTHER_PRINCIPAL,
    PRINCIPAL,
    Bench,
    body,
    entry,
    key,
    killed,
    request,
)
from tests.database.test_file_publications import _child

pytestmark = [pytest.mark.database, pytest.mark.usefixtures("migrated_engine")]

OLD = b"what was there"


@pytest.fixture
def bench(migrated_engine: Engine, tmp_path: Path) -> Bench:
    return Bench(migrated_engine, tmp_path)


def _sealed(
    bench: Bench, entries: list[dict[str, Any]], *, workspace: str = "direct", root: str = ""
) -> str:
    publication = bench.begin(entries, workspace=workspace, root=root)
    contents = {each["item_id"]: body(each["relative_path"]) for each in entries}
    assert {answer["disposition"] for answer in bench.stage(publication, contents)} == {"STAGED"}
    bench.ledger.finalize(CREATOR, publication, bench.manifest(publication))
    return publication


def _replacing(bench: Bench, path: str = "a") -> dict[str, Any]:
    target = bench.roots["direct"] / path
    target.write_bytes(OLD)
    return entry(path, intent="replace", expected_version=bench.stores["direct"].stat(path).version)


def _states(bench: Bench, publication: str) -> tuple[str, dict[str, tuple[str, str | None]]]:
    answer = bench.ledger.status(CREATOR, publication)
    return answer["state"], {
        each["item_id"]: (each["state"], each["reason"]) for each in answer["items"]
    }


def _history(bench: Bench) -> dict[str, tuple[str, int, str]]:
    return {
        row["version_id"]: (row["path"], row["size"], row["cause"])
        for row in bench.rows("file_workspace_versions")
    }


def _attempts(bench: Bench) -> list[str]:
    return [row["attempt_id"] for row in bench.rows("file_publication_attempts")]


def _hold(bench: Bench, kept: str) -> bytes:
    return (bench.roots["direct"] / ".my-pa" / "versions" / kept).read_bytes()


def test_one_pass_publishes_directories_new_files_and_replacements(bench: Bench) -> None:
    """AC-01: every file is what was declared, below the root it was asked for."""
    base = bench.roots["direct"] / "base"
    (base / "there").mkdir(parents=True)
    replaced = _replacing(bench, "base/r") | {"relative_path": "r", "item_id": "r"}
    replaced |= {"sha256": entry("r")["sha256"]}
    paths = ["new/deep/x", "new/y", "there/z"]
    publication = _sealed(bench, [*(entry(path) for path in paths), replaced], root="base")

    assert bench.worker().run_once(PRINCIPAL) == publication

    state, items = _states(bench, publication)
    assert state == "VERIFIED"
    assert set(items.values()) == {("verified", None)}
    for path in [*paths, "r"]:
        assert (base / path).read_bytes() == body(path)
    parents = {row["path"]: row["outcome"] for row in bench.rows("file_publication_parents")}
    assert parents == {"new": "created", "new/deep": "created", "there": "reused"}
    (kept,) = _history(bench)
    assert _history(bench)[kept] == ("base/r", len(OLD), "files.upload.finalize")
    assert _hold(bench, kept) == OLD
    assert kept in {attempt_preimage_id(each) for each in _attempts(bench)}
    assert bench.staged() == []
    assert bench.worker().run_once(PRINCIPAL) is None


@pytest.mark.parametrize(("point", "after"), [("staging", "verified"), ("receipt", "applied")])
def test_a_dead_workers_replacement_is_settled_with_its_history(
    bench: Bench, point: str, after: str
) -> None:
    """AC-06: installed once, the old file is history, and nothing is claimed unseen."""
    publication = _sealed(bench, [_replacing(bench), entry("b")])
    killed("work", _child(bench, worker="worker-1", point=point))
    target = bench.roots["direct"] / "a"
    assert target.read_bytes() == body("a")
    installed = target.stat().st_ino
    assert _history(bench) == {}

    assert bench.worker("worker-2").run_once(PRINCIPAL) is None  # the lease is still held
    bench.at += 61
    assert bench.worker("worker-2").run_once(PRINCIPAL) == publication

    state, items = _states(bench, publication)
    expected = {
        "verified": ("VERIFIED", ("verified", None)),
        "applied": ("PARTIAL", ("applied_unverified", "INSTALLED_VERSION_UNVERIFIED")),
    }[after]
    assert (state, items["a"]) == expected
    assert items["b"] == ("verified", None)  # the sibling was not held up
    assert target.stat().st_ino == installed
    ((kept, row),) = _history(bench).items()
    assert (row, _hold(bench, kept)) == (("a", len(OLD), "files.upload.finalize"), OLD)
    assert len([each for each in _attempts(bench) if attempt_preimage_id(each) == kept]) == 1


def test_a_file_a_dead_worker_moved_out_is_put_back(bench: Bench) -> None:
    """Where names cannot be exchanged, a death can leave the path without its file.

    The moves change the file's version token, so the item is a conflict and not retried.
    """
    publication = _sealed(bench, [_replacing(bench)])
    killed("work", _child(bench, worker="worker-1", point="gap"))
    target = bench.roots["direct"] / "a"
    assert not target.exists()

    bench.at += 61
    assert bench.worker("worker-2").run_once(PRINCIPAL) == publication
    conflict = ("conflict", "external_change_detected")
    assert _states(bench, publication) == ("FAILED", {"a": conflict})
    assert target.read_bytes() == OLD and target.stat().st_nlink == 1
    assert _history(bench) == {}
    assert list((bench.roots["direct"] / ".my-pa" / "versions").iterdir()) == []


def test_a_worker_still_in_its_store_call_is_left_alone(bench: Bench) -> None:
    """Its lease ran out, but it holds the staged object: nothing is settled under it."""
    publication = _sealed(bench, [_replacing(bench)])
    lease = bench.claim()
    assert bench.ledger.start_attempt(lease, "a").attempt_id is not None
    store = bench.stores["direct"]
    os.utime(  # as the store's own first change to it would, so the token proves nothing
        bench.roots["direct"] / ".my-pa" / "staging" / bench.staged()[0]
    )
    bench.at += 61
    with store.exclusive_upload(bench.item(publication, "a")["staged_upload_id"]):
        assert bench.worker("worker-2").run_once(PRINCIPAL) == publication
        assert _states(bench, publication)[1]["a"] == ("applying", None)
    bench.at += 61
    assert bench.worker("worker-3").run_once(PRINCIPAL) == publication
    # Provably nothing happened, so it was tried again, once, and installed.
    assert _states(bench, publication) == ("VERIFIED", {"a": ("verified", None)})
    assert len(_attempts(bench)) == 2


def test_the_worker_holds_the_staged_file_until_the_outcome_is_recorded(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """So whoever takes over a lease that ran out cannot settle an install still going on."""
    publication = _sealed(bench, [entry("a")])
    store, seen = bench.stores["direct"], []
    staged = bench.item(publication, "a")["staged_upload_id"]

    def watched(name: str, owner: object) -> None:
        real = getattr(owner, name)

        def call(*arguments: Any, **more: Any) -> Any:  # noqa: ANN401 - whichever call it is
            with pytest.raises(FileWorkspaceBusyError), store.exclusive_upload(staged):
                pass
            seen.append(name)
            return real(*arguments, **more)

        monkeypatch.setattr(owner, name, call)

    watched("start_attempt", bench.ledger)
    watched("publish_upload", store)
    bench.worker().run_once(PRINCIPAL)
    assert seen == ["start_attempt", "publish_upload"]
    assert _states(bench, publication)[0] == "VERIFIED"


def test_another_writers_file_is_history_and_the_item_a_conflict(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    from my_pa.infrastructure.file_workspace import store as module

    publication = _sealed(bench, [_replacing(bench)])
    target, theirs = bench.roots["direct"] / "a", bench.roots["direct"] / "theirs"
    real = module._rename_at
    intruded: list[bool] = []

    def exchange(*arguments: Any) -> None:  # noqa: ANN401 - the store's own signature
        # Before the first rename that touches the path: the exchange, or the move out.
        if "a" in arguments and not intruded:
            intruded.append(True)
            theirs.write_bytes(b"their work")
            theirs.replace(target)
        real(*arguments)

    monkeypatch.setattr(module, "_rename_at", exchange)
    bench.worker().run_once(PRINCIPAL)

    state, items = _states(bench, publication)
    assert (state, items["a"]) == ("PARTIAL", ("conflict", "EXTERNAL_CHANGE_DISPLACED"))
    (attempt,) = _attempts(bench)
    preimage = attempt_preimage_id(attempt)
    assert set(_history(bench)) == {preimage, displaced_version_id(preimage)}
    assert _hold(bench, preimage) == OLD
    assert _hold(bench, displaced_version_id(preimage)) == b"their work"


def test_a_file_changed_since_begin_is_a_conflict_and_is_not_touched(bench: Bench) -> None:
    """AC-05."""
    publication = _sealed(bench, [_replacing(bench), entry("b"), entry("c")])
    (bench.roots["direct"] / "a").write_bytes(b"edited since")
    (bench.roots["direct"] / "b").write_bytes(body("b"))  # even with the same bytes
    bench.worker().run_once(PRINCIPAL)
    state, items = _states(bench, publication)
    assert state == "PARTIAL"
    assert items == {
        "a": ("conflict", "external_change_detected"),
        "b": ("conflict", "exists"),
        "c": ("verified", None),
    }
    assert (bench.roots["direct"] / "a").read_bytes() == b"edited since"
    assert _history(bench) == {}


def test_a_directory_someone_else_took_ends_only_what_is_below_it(bench: Bench) -> None:
    publication = _sealed(bench, [entry("d/e/x"), entry("y")])
    (bench.roots["direct"] / "d").write_bytes(b"a file now")
    bench.worker().run_once(PRINCIPAL)
    state, items = _states(bench, publication)
    assert (state, items) == (
        "PARTIAL",
        {"d.e.x": ("denied", "parent_unsatisfied"), "y": ("verified", None)},
    )
    outcomes = {row["path"]: row["outcome"] for row in bench.rows("file_publication_parents")}
    assert outcomes == {"d": "externally_changed", "d/e": "cancelled"}


@dataclass
class Standing:
    """A remote client's standing, which an operator may end at any moment."""

    principal_id: str = PRINCIPAL
    oauth_client_id: str = "client"
    write_allowed: bool = True
    capability_purposes: frozenset[Any] = frozenset(
        {
            (Capability.FILES_UPLOAD_FINALIZE, Purpose.FILE_WORKSPACE_AUTHORING),
            (Capability.FILES_MKDIR, Purpose.FILE_WORKSPACE_AUTHORING),
        }
    )
    asked: list[str] = field(default_factory=list)
    until: int = 10**6

    def standing(self, client_ref: str, *, now: datetime) -> Standing | None:
        del now
        self.asked.append(client_ref)
        return self if len(self.asked) <= self.until else None


def _sealed_by_a_client(bench: Bench) -> PublicationCreator:
    """`d/a` and `d/b`, from a remote client."""
    client = PublicationCreator(PRINCIPAL, "remote_client:gcrt_" + "a" * 40)
    entries = [entry("d/a"), entry("d/b")]
    publication = str(bench.ledger.begin(client, request(entries))["publication_id"])
    manifest = bench.manifest(publication)
    items = [
        {
            "item_id": each["item_id"],
            "issuance_id": each["item_id"],
            "expected_generation": 0,
            "text": body(each["relative_path"]).decode(),
        }
        for each in entries
    ]
    bench.ledger.stage(client, publication, manifest, items)
    bench.ledger.finalize(client, publication, manifest)
    return client


@pytest.mark.parametrize(
    "changed",
    [
        {"principal_id": OTHER_PRINCIPAL},
        {"write_allowed": False},
        {"capability_purposes": frozenset()},
    ],
)
def test_a_client_that_may_not_write_changes_nothing(bench: Bench, changed: dict[str, Any]) -> None:
    _sealed_by_a_client(bench)
    bench.worker(standing=Standing(**changed)).run_once(PRINCIPAL)
    assert not (bench.roots["direct"] / "d").exists()
    assert bench.rows("file_publications")[0]["state"] == "FAILED"


@pytest.mark.parametrize("until", [0, 1, 2])
def test_a_client_that_lost_its_grant_changes_nothing_more(bench: Bench, until: int) -> None:
    """AC-08: read again before each directory and each file."""
    client = _sealed_by_a_client(bench)
    standing = Standing(until=until)
    bench.worker(standing=standing).run_once(PRINCIPAL)
    assert (bench.roots["direct"] / "d").exists() is (until > 0)
    assert (bench.roots["direct"] / "d" / "a").exists() is (until > 1)
    assert not (bench.roots["direct"] / "d" / "b").exists()
    assert bench.rows("file_publications")[0]["state"] in {"FAILED", "PARTIAL"}
    assert set(standing.asked) == {client.client_ref}


@pytest.mark.parametrize("granted", [Capability.FILES_UPLOAD_FINALIZE, Capability.FILES_MKDIR])
def test_a_directory_and_a_file_each_need_their_own_grant(
    bench: Bench, granted: Capability
) -> None:
    _sealed_by_a_client(bench)
    only = frozenset({(granted, Purpose.FILE_WORKSPACE_AUTHORING)})
    bench.worker(standing=Standing(capability_purposes=only)).run_once(PRINCIPAL)
    assert (bench.roots["direct"] / "d").exists() is (granted is Capability.FILES_MKDIR)
    assert not (bench.roots["direct"] / "d" / "a").exists()
    made = granted is Capability.FILES_MKDIR
    assert bench.rows("file_publications")[0]["state"] == ("PARTIAL" if made else "FAILED")


@pytest.mark.parametrize(
    ("there", "outcome", "state"),
    [("directory", "reused", "VERIFIED"), ("file", "externally_changed", "FAILED")],
)
def test_a_directory_that_is_there_needs_no_grant(
    bench: Bench, there: str, outcome: str, state: str
) -> None:
    root = bench.roots["direct"] / "d"
    if there == "directory":
        root.mkdir()
    _sealed_by_a_client(bench)
    if there == "file":  # one that is there from the start is refused at begin
        root.write_bytes(OLD)
    only = frozenset({(Capability.FILES_UPLOAD_FINALIZE, Purpose.FILE_WORKSPACE_AUTHORING)})
    bench.worker(standing=Standing(capability_purposes=only)).run_once(PRINCIPAL)
    assert [row["outcome"] for row in bench.rows("file_publication_parents")] == [outcome]
    assert bench.rows("file_publications")[0]["state"] == state


@pytest.mark.parametrize("done", [0, 1, 2])
def test_a_stop_is_obeyed_before_the_next_effect_and_nothing_is_lost(
    bench: Bench, done: int
) -> None:
    """One directory and two files; the next process goes on where this one stopped."""
    publication = _sealed(bench, [entry("d/a"), entry("d/b")])
    looked: list[int] = []

    def stopping() -> bool:
        looked.append(1)
        return len(looked) > done

    root = bench.roots["direct"] / "d"
    bench.worker(stopping=stopping).run_once(PRINCIPAL)
    assert [each.exists() for each in (root, root / "a", root / "b")].count(True) == done
    assert bench.rows("file_publication_attempts", publication, "settled_at IS NULL") == []
    assert bench.worker("worker-2").run_once(PRINCIPAL) is None  # until the lease runs out
    bench.at += 61
    assert bench.worker("worker-2").run_once(PRINCIPAL) == publication
    assert _states(bench, publication)[0] == "VERIFIED"


def test_a_volume_that_fails_for_now_is_tried_again_after_the_lease(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    publication = _sealed(bench, [entry("a"), entry("b")])
    store = bench.stores["direct"]
    real = store.publish_upload

    def failing(*arguments: Any, **more: Any) -> Any:  # noqa: ANN401 - the store's own signature
        if arguments[1] == "a":
            raise FileWorkspaceUnavailableError(errno.EIO)
        return real(*arguments, **more)

    monkeypatch.setattr(store, "publish_upload", failing)
    bench.worker().run_once(PRINCIPAL)
    assert _states(bench, publication)[1] == {
        "a": ("retryable_error", "unavailable"),
        "b": ("verified", None),
    }
    assert bench.worker("worker-2").run_once(PRINCIPAL) is None
    monkeypatch.undo()
    bench.at += 61
    bench.worker("worker-2").run_once(PRINCIPAL)
    assert _states(bench, publication)[0] == "VERIFIED"


def test_a_cancel_during_the_work_stops_the_next_file(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-07: the file being installed is recorded; no other is begun."""
    publication = _sealed(bench, [entry("a"), entry("b")])
    store = bench.stores["direct"]
    real = store.publish_upload

    def cancelling(*arguments: Any, **more: Any) -> Any:  # noqa: ANN401 - the store's own signature
        bench.ledger.cancel(CREATOR, publication)
        return real(*arguments, **more)

    monkeypatch.setattr(store, "publish_upload", cancelling)
    bench.worker().run_once(PRINCIPAL)
    state, items = _states(bench, publication)
    assert state == "PARTIAL"
    assert items["a"] == ("verified", None)
    assert items["b"][0] == "cancelled"
    assert not (bench.roots["direct"] / "b").exists()


@pytest.mark.parametrize("settled", [0, 1])
def test_a_cancel_between_files_closes_the_publication_in_the_same_pass(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, settled: int
) -> None:
    """No attempt is open then, so no outcome is left to come that would close it."""
    publication = _sealed(bench, [entry("a"), entry("b")])
    renew, passed = bench.ledger.renew, []

    def cancelling(lease: PublicationLease) -> PublicationLease:
        if len(passed) == settled:
            bench.ledger.cancel(CREATOR, publication)
        passed.append(lease)
        return renew(lease)

    monkeypatch.setattr(bench.ledger, "renew", cancelling)
    bench.worker().run_once(PRINCIPAL)
    state, items = _states(bench, publication)
    assert state == ("PARTIAL" if settled else "CANCELLED")
    assert [items[name][0] for name in ("a", "b")].count("cancelled") == 2 - settled
    assert (_holds(bench), bench.staged()) == (0, [])


def test_a_cancel_just_before_a_file_is_begun_ends_the_pass_quietly(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker has already read that the item is ready; only the fence tells it now."""
    publication = _sealed(bench, [entry("a"), entry("b")])
    store = bench.stores["direct"]
    real = store.exclusive_upload

    def cancelling(upload_id: str) -> Any:  # noqa: ANN401 - the store's own signature
        bench.ledger.cancel(CREATOR, publication)
        return real(upload_id)

    with monkeypatch.context() as patched:
        patched.setattr(store, "exclusive_upload", cancelling)
        patched.setattr(bench.ledger, "sweep", lambda _principal: None)
        assert bench.worker().run_once(PRINCIPAL) == publication
    state, items = _states(bench, publication)
    assert (state, {each[0] for each in items.values()}) == ("CANCELLED", {"cancelled"})
    assert _attempts(bench) == []
    assert not (bench.roots["direct"] / "a").exists()


def test_an_approval_workspace_is_never_claimed(bench: Bench) -> None:
    _sealed(bench, [entry("a")], workspace="work")
    assert bench.worker().run_once(PRINCIPAL) is None
    assert bench.rows("file_publications")[0]["state"] == "SEALED"
    assert LOCAL.split(":")[0] != "remote_client"


def _holds(bench: Bench) -> int:
    return sum(row["state"] == "held" for row in bench.rows("file_publication_reservations"))


@pytest.mark.parametrize("workspace", ["direct", "work"])
def test_a_pass_with_nothing_to_install_gives_abandoned_uploads_back(
    bench: Bench, workspace: str
) -> None:
    """Nobody finalized or cancelled it, so only the worker can end it."""
    publication = bench.begin([entry("a")], workspace=workspace)
    bench.stage(publication, {"a": body("a")})
    held = _holds(bench)
    assert held > 0
    assert bench.worker().run_once(PRINCIPAL) is None
    assert _holds(bench) == held  # it is not idle yet
    bench.at += 8 * 24 * 3600
    assert bench.worker().run_once(PRINCIPAL) is None
    assert _states(bench, publication)[0] == "EXPIRED"
    assert (_holds(bench), bench.staged(workspace)) == (0, [])


def test_something_else_under_a_staged_name_is_kept_and_holds_up_no_other(bench: Bench) -> None:
    first, second = (
        bench.begin([entry(path)], request_key=key(number))
        for number, path in enumerate(("a", "b"), 1)
    )
    bench.stage(first, {"a": body("a")})
    bench.stage(second, {"b": body("b")})
    staging = bench.roots["direct"] / ".my-pa" / "staging"
    (staged,) = (each for each in staging.iterdir() if each.read_bytes() == body("a"))
    staged.unlink()
    staged.mkdir()
    for publication in (first, second):
        bench.ledger.cancel(CREATOR, publication)
    bench.worker().run_once(PRINCIPAL)
    assert [each.name for each in staging.iterdir()] == [staged.name]
    assert _holds(bench) > 0
    staged.rmdir()
    bench.worker().run_once(PRINCIPAL)
    assert (_holds(bench), list(staging.iterdir())) == (0, [])


def test_a_volume_that_is_away_during_the_sweep_does_not_undo_the_work(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    publication = _sealed(bench, [entry("a")])

    def away(*_: object, **__: object) -> None:
        raise FileWorkspaceUnavailableError(errno.EIO)

    other = bench.begin([entry("b")], request_key=key(1))
    bench.stage(other, {"b": body("b")})
    bench.ledger.cancel(CREATOR, other)
    monkeypatch.setattr(bench.stores["direct"], "discard_upload", away)
    assert bench.worker().run_once(PRINCIPAL) == publication
    assert _states(bench, publication)[0] == "VERIFIED"


def _abandoned(bench: Bench, number: int, *, workspace: str) -> str:
    """Staged, then cancelled: only a sweep gives its bytes and its space back."""
    publication = bench.begin([entry("a")], workspace=workspace, request_key=key(number))
    bench.stage(publication, {"a": body("a")})
    bench.ledger.cancel(CREATOR, publication)
    return publication


def _held_by(bench: Bench) -> set[str]:
    rows = bench.rows("file_publication_reservations")
    return {row["publication_id"] for row in rows if row["state"] == "held"}


def test_one_publication_that_cannot_be_swept_holds_up_no_other(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = (_abandoned(bench, number, workspace="direct") for number in (1, 2))
    store, stuck = bench.stores["direct"], bench.item(first, "a")["staged_upload_id"]
    real = store.discard_upload

    def discard(upload_id: str) -> bool:
        if upload_id == stuck:
            raise FileWorkspaceUnavailableError
        return real(upload_id)

    monkeypatch.setattr(store, "discard_upload", discard)
    assert _held_by(bench) == {first, second}
    for _ in range(2):
        bench.worker().run_once(PRINCIPAL)
        assert _held_by(bench) == {first}
    monkeypatch.undo()
    bench.worker().run_once(PRINCIPAL)
    assert (_held_by(bench), bench.staged()) == (set(), [])


def test_as_many_stuck_publications_as_a_sweep_takes_starve_no_newer_one(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In one sweep, and with some at the same instant and some later."""
    stuck = {_abandoned(bench, number, workspace="direct") for number in (1, 2)}
    bench.at += 1
    stuck.add(_abandoned(bench, 3, workspace="direct"))
    bench.at += 1
    newer = {_abandoned(bench, number, workspace="direct") for number in (4, 5, 6)}
    store = bench.stores["direct"]
    names = {bench.item(each, "a")["staged_upload_id"] for each in stuck}
    real = store.discard_upload

    def discard(upload_id: str) -> bool:
        if upload_id in names:
            raise FileWorkspaceUnavailableError
        return real(upload_id)

    with monkeypatch.context() as patched:
        patched.setattr(store, "discard_upload", discard)
        assert _held_by(bench) == stuck | newer
        for _ in range(2):  # three newer ones, two to a sweep at least
            bench.ledger.sweep(PRINCIPAL, limit=2)
        assert _held_by(bench) == stuck
    for _ in range(2):
        bench.ledger.sweep(PRINCIPAL, limit=2)
    assert _held_by(bench) == set()


@pytest.mark.parametrize("away", ["direct", "work"])
def test_a_workspace_that_is_away_takes_no_turn_from_the_other(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, away: str
) -> None:
    """Its publications are the oldest, and as many as one sweep takes."""
    stuck = {_abandoned(bench, number, workspace=away) for number in (1, 2)}
    bench.at += 1
    _abandoned(bench, 3, workspace="work" if away == "direct" else "direct")
    space = {space.workspace_id: space for space in bench.spaces}[away]

    def failing(*_: object) -> None:
        raise FileWorkspaceUnavailableError

    with monkeypatch.context() as patched:
        patched.setattr(space.staging_store, "exclusive_upload", failing)
        bench.ledger.sweep(PRINCIPAL, limit=2)
    assert _held_by(bench) == stuck
    bench.ledger.sweep(PRINCIPAL, limit=2)
    assert _held_by(bench) == set()


def test_a_workspace_no_longer_configured_keeps_its_own_and_stops_no_other(bench: Bench) -> None:
    kept, _given_back = (
        _abandoned(bench, 1, workspace="work"),
        _abandoned(bench, 2, workspace="direct"),
    )
    without = FilePublicationLedger.__new__(FilePublicationLedger)
    without.__dict__.update(vars(bench.ledger))
    without._spaces = {"direct": bench.ledger._spaces["direct"]}  # type: ignore[misc]
    without.sweep(PRINCIPAL)
    assert _held_by(bench) == {kept}
    bench.ledger.sweep(PRINCIPAL)
    assert _held_by(bench) == set()


def test_a_cancel_while_a_directory_is_made_ends_the_pass_quietly(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The directory is there and stays; its row keeps what the cancel said."""
    other = _abandoned(bench, 1, workspace="direct")
    publication = _sealed(bench, [entry("d/e/x"), entry("y")])
    store = bench.stores["direct"]
    real = store.mkdir

    def cancelling(path: str, **more: Any) -> Any:  # noqa: ANN401 - the store's own signature
        made = real(path, **more)
        bench.ledger.cancel(CREATOR, publication)
        return made

    monkeypatch.setattr(store, "mkdir", cancelling)
    assert bench.worker().run_once(PRINCIPAL) == publication
    state, items = _states(bench, publication)
    assert (state, {each[0] for each in items.values()}) == ("CANCELLED", {"cancelled"})
    assert (bench.roots["direct"] / "d").is_dir()
    assert list((bench.roots["direct"] / "d").iterdir()) == []
    outcomes = {row["path"]: row["outcome"] for row in bench.rows("file_publication_parents")}
    assert outcomes == {"d": "cancelled", "d/e": "cancelled"}
    assert other and _held_by(bench) == set()  # and the sweep ran


def test_a_directory_that_goes_again_is_an_external_change(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    publication = _sealed(bench, [entry("d/x"), entry("y")])
    there = bench.roots["direct"] / "d"
    there.mkdir()
    store = bench.stores["direct"]
    real = store.stat

    def gone(path: str, **more: Any) -> Any:  # noqa: ANN401 - the store's own signature
        if path == "d":
            there.rmdir()
        return real(path, **more)

    monkeypatch.setattr(store, "stat", gone)
    bench.worker().run_once(PRINCIPAL)
    assert _states(bench, publication) == (
        "PARTIAL",
        {"d.x": ("denied", "parent_unsatisfied"), "y": ("verified", None)},
    )
    (parent,) = bench.rows("file_publication_parents")
    assert parent["outcome"] == "externally_changed"


def test_staged_bytes_that_changed_since_the_seal_are_not_installed(bench: Bench) -> None:
    publication = _sealed(bench, [entry("a"), entry("b")])
    staging = bench.roots["direct"] / ".my-pa" / "staging"
    (staged,) = (each for each in staging.iterdir() if each.read_bytes() == body("a"))
    staged.write_bytes(body("other"))
    bench.worker().run_once(PRINCIPAL)
    state, items = _states(bench, publication)
    assert (state, items["b"]) == ("PARTIAL", ("verified", None))
    assert items["a"] == ("refused", "digest_mismatch")
    assert not (bench.roots["direct"] / "a").exists()


def test_an_attempt_is_reconciled_only_by_a_later_lease(bench: Bench) -> None:
    """Its own worker knows what it did, or is still doing it."""
    publication = _sealed(bench, [entry("a")])
    lease = bench.claim()
    attempt = bench.ledger.start_attempt(lease, "a").attempt_id
    assert attempt is not None
    with pytest.raises(StalePublicationLease):
        bench.ledger.reconcile(lease, attempt)
    assert _states(bench, publication)[1]["a"] == ("applying", None)


def test_an_approval_apply_that_died_is_never_tried_again_from_the_staged_file(
    bench: Bench,
) -> None:
    """The operator applies a copy, so an unmoved staged object proves nothing."""
    publication = _sealed(bench, [entry("a")], workspace="work")
    attempt = bench.ledger.start_attempt(bench.claim(), "a").attempt_id
    assert attempt is not None
    bench.at += 61
    bench.ledger.reconcile(bench.claim("worker-2"), attempt)
    assert _states(bench, publication)[1]["a"][0] == "indeterminate"


def test_a_file_that_takes_longer_than_the_lease_is_recorded_and_the_next_pass_goes_on(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No lease is renewed inside the store: it may settle late, but begins nothing late."""
    publication = _sealed(bench, [entry("a"), entry("b")])
    store = bench.stores["direct"]
    real = store.publish_upload

    def slow(*arguments: Any, **more: Any) -> Any:  # noqa: ANN401 - the store's own signature
        bench.at += 600
        return real(*arguments, **more)

    with monkeypatch.context() as slowly:
        slowly.setattr(store, "publish_upload", slow)
        bench.worker().run_once(PRINCIPAL)
    states = _states(bench, publication)[1]
    assert (states["a"], states["b"][0]) == (("verified", None), "staged")
    bench.worker("worker-2").run_once(PRINCIPAL)
    assert _states(bench, publication)[0] == "VERIFIED"
    assert len(bench.rows("file_publication_attempts")) == 2

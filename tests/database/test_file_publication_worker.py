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

from my_pa.application.file_publication import PublicationCreator, PublicationLease
from my_pa.contracts.ports import FileWorkspaceBusyError, FileWorkspaceUnavailableError
from my_pa.domain.files.publication import attempt_preimage_id, displaced_version_id
from my_pa.domain.identity.operation import Capability
from my_pa.domain.identity.purpose import Purpose
from tests.database.file_publication_harness import (
    CREATOR,
    LOCAL,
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

    def exchange(*arguments: Any) -> None:  # noqa: ANN401 - the store's own signature
        if arguments[-1] == "a":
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
        {(Capability.FILES_UPLOAD_FINALIZE, Purpose.FILE_WORKSPACE_AUTHORING)}
    )
    asked: list[str] = field(default_factory=list)
    until: int = 10**6

    def standing(self, client_ref: str, *, now: datetime) -> Standing | None:
        del now
        self.asked.append(client_ref)
        return self if len(self.asked) <= self.until else None


@pytest.mark.parametrize("until", [0, 1, 2])
def test_a_client_that_lost_its_grant_changes_nothing_more(bench: Bench, until: int) -> None:
    """AC-08: read again before each directory and each file."""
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
    standing = Standing(until=until)
    bench.worker(standing=standing).run_once(PRINCIPAL)
    assert (bench.roots["direct"] / "d").exists() is (until > 0)
    assert (bench.roots["direct"] / "d" / "a").exists() is (until > 1)
    assert not (bench.roots["direct"] / "d" / "b").exists()
    assert bench.rows("file_publications")[0]["state"] in {"FAILED", "PARTIAL"}
    assert set(standing.asked) == {client.client_ref}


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

    monkeypatch.setattr(bench.ledger, "sweep", away)
    assert bench.worker().run_once(PRINCIPAL) == publication
    assert _states(bench, publication)[0] == "VERIFIED"

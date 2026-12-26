"""BWFP WP5: a publication in an approval workspace, one decision for each mutation."""

# ruff: noqa: ANN401 - patched calls take whatever the real one does

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine

from my_pa.application import file_publication_approval as approval_module
from my_pa.application.file_publication import InstallOutcome, StalePublicationLease
from my_pa.application.file_publication_approval import PublicationApprovals
from my_pa.application.file_workspace import pending_binding
from my_pa.application.file_workspace_approval import (
    COPY_VERSION,
    ApprovalRefused,
    FileApprovalOperator,
    _Context,
)
from my_pa.contracts.ports import FilePendingStatus, FileWorkspaceUnavailableError
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.files.publication import (
    ExternalChangeDisplaced,
    UncertainInstall,
    attempt_preimage_id,
    attempt_upload_id,
)
from my_pa.domain.files.publication_ledger import AttemptOutcome
from my_pa.infrastructure.file_workspace import store as store_module
from my_pa.infrastructure.persistence.file_workspace import SqlFileWorkspaceRepository
from tests.database.file_publication_harness import (
    CREATOR,
    PRINCIPAL,
    Bench,
    body,
    entry,
    key,
    killed,
)
from tests.database.test_file_publications import _child

pytestmark = [pytest.mark.database, pytest.mark.usefixtures("migrated_engine")]

OLD = b"what was there"


@pytest.fixture
def bench(migrated_engine: Engine, tmp_path: Path) -> Bench:
    return Bench(migrated_engine, tmp_path)


def _sealed(bench: Bench, *entries: dict[str, Any], **more: Any) -> str:
    publication = bench.begin(entries, workspace="work", **more)
    bench.stage(publication, {each["item_id"]: body(each["relative_path"]) for each in entries})
    bench.ledger.finalize(CREATOR, publication, bench.manifest(publication))
    return publication


def _replacing(bench: Bench, path: str = "a") -> dict[str, Any]:
    (bench.roots["work"] / path).write_bytes(OLD)
    version = bench.stores["work"].stat(path).version
    return entry(path, intent="replace", expected_version=version)


def _states(bench: Bench, publication: str) -> tuple[str, dict[str, tuple[str, str | None]]]:
    answer = bench.ledger.status(CREATOR, publication)
    return answer["state"], {
        each["item_id"]: (each["state"], each["reason"]) for each in answer["items"]
    }


def _parents(bench: Bench) -> dict[str, str]:
    return {row["path"]: row["outcome"] for row in bench.rows("file_publication_parents")}


def _asked(bench: Bench) -> dict[str, str]:
    """The live requests, by the path each one changes."""
    changes = bench.pending.list_changes(limit=100)
    return {change.arguments["path"]: change.pending_change_id for change in changes}


def _record(bench: Bench, change_id: str) -> tuple[str, str | None]:
    change = bench.pending.get(change_id)
    assert change is not None
    return change.status.value, change.reason


def _versions(bench: Bench) -> dict[str, bytes]:
    directory = bench.roots["work"] / ".my-pa" / "versions"
    return (
        {path.name: path.read_bytes() for path in directory.iterdir()} if directory.exists() else {}
    )


def _visible(bench: Bench) -> dict[str, bytes | None]:
    root = bench.roots["work"]
    return {
        str(path.relative_to(root)): path.read_bytes() if path.is_file() else None
        for path in sorted(root.rglob("*"))
        if ".my-pa" not in path.parts
    }


def _given_back(bench: Bench) -> None:
    """After the sweep nothing is staged, on either side, and no space is held."""
    bench.at += 1
    bench.ledger.sweep(PRINCIPAL)
    assert bench.staged("state") == bench.staged("work") == []
    assert "held" not in bench.space()


def _refused(call: Callable[[], object]) -> str:
    with pytest.raises(ApprovalRefused) as caught:
        call()
    return caught.value.reason


# ---- the ordinary course ---------------------------------------------------------------


def test_every_change_is_asked_for_at_once_and_nothing_is_applied_before_its_approval(
    bench: Bench,
) -> None:
    """AC-05: one request per directory and per file; each says what it belongs to."""
    publication = _sealed(bench, _replacing(bench), entry("p/q/x"))
    before = _visible(bench)
    assert bench.requester().run_once(PRINCIPAL) == 4
    asked = _asked(bench)
    assert set(asked) == {"a", "p", "p/q", "p/q/x"}
    assert _visible(bench) == before
    assert _states(bench, publication)[0] == "AWAITING_APPROVAL"
    assert bench.requester().run_once(PRINCIPAL) == 0  # nothing is asked for twice
    listed = {each["pending_change_id"]: each for each in bench.operator.list_pending("work")}
    assert set(listed) == set(asked.values())
    change = bench.pending.get(asked["p/q/x"])
    assert change is not None
    assert change.arguments["publication"]["parent_path"] == "p/q"

    # No child before its parent; refused, it stays pending.
    assert _refused(lambda: bench.approve(asked["p/q/x"])) == "parent_not_applied"
    assert _refused(lambda: bench.approve(asked["p/q"])) == "parent_not_applied"
    assert _visible(bench) == before
    for path in ("p", "p/q", "p/q/x", "a"):
        assert _states(bench, publication)[0] == "AWAITING_APPROVAL"
        assert bench.approve(asked[path])["status"] == "applied"
    state, items = _states(bench, publication)
    assert (state, set(items.values())) == ("VERIFIED", {("verified", None)})
    assert _parents(bench) == {"p": "created", "p/q": "created"}
    assert _visible(bench) == {
        "a": body("a"), "p": None, "p/q": None, "p/q/x": body("p/q/x"),
    }  # fmt: skip
    (row,) = bench.rows("file_workspace_versions")
    assert _versions(bench) == {row["version_id"]: OLD}
    assert _refused(lambda: bench.approve(asked["a"])) == "not_pending"
    _given_back(bench)


def test_a_mixed_decision_keeps_each_result(bench: Bench) -> None:
    """AC-07: a denied directory ends only what is below it."""
    publication = _sealed(bench, entry("a"), entry("b"), entry("p/q/x"))
    bench.requester().run_once(PRINCIPAL)
    asked = _asked(bench)
    assert bench.operator.deny("work", asked["p"])["status"] == "denied"
    assert _record(bench, asked["p/q"]) == ("denied", "cancelled")
    assert _record(bench, asked["p/q/x"]) == ("denied", "parent_unsatisfied")
    assert bench.operator.deny("work", asked["b"])["status"] == "denied"
    assert _states(bench, publication)[0] == "AWAITING_APPROVAL"
    assert bench.approve(asked["a"])["status"] == "applied"
    state, items = _states(bench, publication)
    assert state == "PARTIAL"
    assert items == {
        "a": ("verified", None),
        "b": ("denied", "approval_denied"),
        "p.q.x": ("denied", "parent_unsatisfied"),
    }
    assert _visible(bench) == {"a": body("a")}
    _given_back(bench)


@pytest.mark.parametrize("who", ["requester", "operator-list", "operator-approve"])
def test_requests_that_run_out_end_without_a_change(bench: Bench, who: str) -> None:
    publication = _sealed(bench, entry("a"), entry("p/x"))
    bench.requester().run_once(PRINCIPAL)
    asked = _asked(bench)
    bench.at += 901
    if who == "requester":
        assert bench.requester().run_once(PRINCIPAL) == 0
    elif who == "operator-list":
        assert bench.operator.list_pending("work") == []
    else:
        assert bench.approve(asked["a"])["status"] == "expired"
    state, items = _states(bench, publication)
    assert state == "FAILED"
    assert items["a"] == ("expired", "approval_expired")
    # Below a directory that ran out, whichever of the two was reached first.
    assert items["p.x"] in {("expired", "approval_expired"), ("denied", "parent_unsatisfied")}
    assert _visible(bench) == {} and _asked(bench) == {}
    _given_back(bench)


# ---- the ledger decides whether a request still stands ------------------------------------


def test_a_request_of_a_cancelled_publication_cannot_be_applied(bench: Bench) -> None:
    """The record still says pending: only the ledger knows."""
    publication = _sealed(bench, entry("a"), entry("p/x"))
    bench.requester().run_once(PRINCIPAL)
    asked = _asked(bench)
    bench.ledger.cancel(CREATOR, publication)
    assert _record(bench, asked["a"])[0] == "pending"
    assert bench.approve(asked["a"])["status"] == "denied"
    assert _record(bench, asked["p/x"]) == ("denied", "cancelled")
    assert _visible(bench) == {}
    assert _states(bench, publication)[0] == "CANCELLED"
    _given_back(bench)


def test_a_cancel_while_the_operator_applies_lets_that_one_settle(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    publication = _sealed(bench, entry("a"), entry("b"))
    bench.requester().run_once(PRINCIPAL)
    asked = _asked(bench)
    store = bench.stores["work"]
    real = store.publish_upload

    def cancelled_meanwhile(*arguments: Any, **more: Any) -> Any:
        bench.ledger.cancel(CREATOR, publication)
        return real(*arguments, **more)

    monkeypatch.setattr(store, "publish_upload", cancelled_meanwhile)
    assert bench.approve(asked["a"])["status"] == "applied"
    monkeypatch.undo()
    assert _states(bench, publication) == (
        "PARTIAL", {"a": ("verified", None), "b": ("cancelled", None)},
    )  # fmt: skip
    assert bench.approve(asked["b"])["status"] == "denied"
    assert _visible(bench) == {"a": body("a")}
    _given_back(bench)


def test_a_cancel_while_a_directory_is_made_keeps_what_the_cancel_said(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The directory is there and stays; nothing goes into it."""
    publication = _sealed(bench, entry("p/x"))
    bench.requester().run_once(PRINCIPAL)
    asked = _asked(bench)
    store = bench.stores["work"]
    real = store.mkdir

    def then_cancelled(*arguments: Any, **more: Any) -> Any:
        made = real(*arguments, **more)
        bench.ledger.cancel(CREATOR, publication)
        return made

    monkeypatch.setattr(store, "mkdir", then_cancelled)
    assert bench.approve(asked["p"])["status"] == "applied"
    monkeypatch.undo()
    assert _visible(bench) == {"p": None}
    assert _parents(bench) == {"p": "cancelled"}
    assert _asked(bench) == {}
    assert _states(bench, publication)[0] == "CANCELLED"
    _given_back(bench)


def test_a_directory_on_a_volume_that_is_away_is_made_later(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Approved once is enough; the operator is told that it is not known to be done."""
    _sealed(bench, entry("p/x"))
    bench.requester().run_once(PRINCIPAL)
    asked = _asked(bench)

    def away(*_arguments: Any, **_more: Any) -> Any:
        raise FileWorkspaceUnavailableError

    monkeypatch.setattr(bench.stores["work"], "mkdir", away)
    assert bench.approve(asked["p"])["status"] == "applying"
    bench.operator.reconcile("work")  # still away: it stays as it is
    assert _record(bench, asked["p"]) == ("applying", None)
    monkeypatch.undo()
    assert bench.approve(asked["p/x"])["status"] == "applied"  # which settles that one first
    assert _parents(bench) == {"p": "created"}


def test_an_operator_taken_for_dead_records_no_outcome(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    publication = _sealed(bench, entry("a"))
    bench.requester().run_once(PRINCIPAL)
    change_id = _asked(bench)["a"]
    store = bench.stores["work"]
    real = store.publish_upload

    def taken(*arguments: Any, **more: Any) -> Any:
        done = real(*arguments, **more)
        assert bench.ledger.take(PRINCIPAL, publication, "someone-else") is not None
        return done

    monkeypatch.setattr(store, "publish_upload", taken)
    assert bench.approve(change_id)["status"] == "applying"
    monkeypatch.undo()
    assert _states(bench, publication)[1]["a"] == ("applying", None)
    bench.operator.reconcile("work")
    assert _states(bench, publication)[1]["a"][0] != "applying"
    assert _visible(bench) == {"a": body("a")}


def test_a_cancel_just_before_the_attempt_wins(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    publication = _sealed(bench, entry("a"))
    bench.requester().run_once(PRINCIPAL)
    asked = _asked(bench)
    real = bench.ledger.start_attempt

    def cancelled_first(*arguments: Any) -> Any:
        bench.ledger.cancel(CREATOR, publication)
        return real(*arguments)

    monkeypatch.setattr(bench.ledger, "start_attempt", cancelled_first)
    assert _refused(lambda: bench.approve(asked["a"])) == "not_pending"
    assert bench.rows("file_publication_attempts") == []
    assert _visible(bench) == {}


def test_a_cancel_just_before_a_directory_is_made_wins(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    publication = _sealed(bench, entry("p/x"))
    bench.requester().run_once(PRINCIPAL)
    change = _asked(bench)["p"]
    real = bench.ledger.approve_parent

    def cancelled_first(*arguments: Any) -> Any:
        bench.ledger.cancel(CREATOR, publication)
        return real(*arguments)

    monkeypatch.setattr(bench.ledger, "approve_parent", cancelled_first)
    assert _refused(lambda: bench.approve(change)) == "not_pending"
    monkeypatch.undo()
    assert _visible(bench) == {}
    bench.operator.reconcile("work")
    assert _states(bench, publication)[0] == "CANCELLED"
    _given_back(bench)


@pytest.mark.parametrize("field", ["path", "expected_version", "sha256", "parent_path"])
def test_a_record_that_is_not_what_the_ledger_asked_for_is_refused(
    bench: Bench, field: str
) -> None:
    """The digest covers the record; this is a record changed before the review."""
    publication = _sealed(bench, _replacing(bench))
    bench.requester().run_once(PRINCIPAL)
    change = bench.pending.get(_asked(bench)["a"])
    assert change is not None
    if field == "sha256":
        forged = replace(change, sha256="0" * 64)
    elif field == "parent_path":
        named = {**change.arguments["publication"], "parent_path": "elsewhere"}
        forged = replace(change, arguments={**change.arguments, "publication": named})
    else:
        value = "other" if field == "path" else None
        forged = replace(change, arguments={**change.arguments, field: value})
    bench.pending.replace(forged)
    assert _refused(lambda: bench.approve(change.pending_change_id)) == "ledger_mismatch"
    assert _refused(lambda: bench.operator.deny("work", change.pending_change_id)) == (
        "ledger_mismatch"
    )
    assert _visible(bench) == {"a": OLD}
    assert _states(bench, publication)[1]["a"][0] == "pending_approval"


def test_a_stale_digest_changes_nothing(bench: Bench) -> None:
    publication = _sealed(bench, entry("a"))
    bench.requester().run_once(PRINCIPAL)
    asked = _asked(bench)
    assert _refused(lambda: bench.operator.approve("work", asked["a"], "0" * 64)) == (
        "binding_mismatch"
    )
    assert _visible(bench) == {}
    assert _states(bench, publication)[1]["a"][0] == "pending_approval"


def test_an_operator_without_the_ledger_decides_no_publication_change(bench: Bench) -> None:
    _sealed(bench, entry("a"))
    bench.requester().run_once(PRINCIPAL)
    change_id = _asked(bench)["a"]
    change = bench.pending.get(change_id)
    assert change is not None
    alone = FileApprovalOperator(
        workspaces=bench.spaces,
        unit_of_work=bench.unit_of_work,
        standing=None,
        remote_writes_enabled=True,
        apply_stores={"work": bench.stores["work"]},
        clock=bench.now,
    )
    for call in (
        lambda: alone.approve("work", change_id, pending_binding(change)),
        lambda: alone.deny("work", change_id),
        lambda: alone.reconcile("work"),
    ):
        assert _refused(call) == "publications_unavailable"
    assert _record(bench, change_id) == ("pending", None)


def test_a_request_whose_record_is_gone_does_not_hold_the_publication_open(bench: Bench) -> None:
    publication = _sealed(bench, entry("a"), entry("p/x"))
    bench.requester().run_once(PRINCIPAL)
    for record in (bench.roots["state"] / ".my-pa" / "pending").glob("*.json"):
        record.unlink()
    bench.requester().run_once(PRINCIPAL)
    assert _states(bench, publication) == (
        "FAILED",
        {"a": ("denied", "approval_denied"), "p.x": ("denied", "parent_unsatisfied")},
    )


def test_a_record_that_was_never_tied_to_its_row_is_closed(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A requester that died in between: the next one asks again."""
    publication = _sealed(bench, entry("a"))

    def died(*_arguments: Any, **_more: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(bench.ledger, "link_pending", died)
    with pytest.raises(KeyboardInterrupt):
        bench.requester().run_once(PRINCIPAL)
    monkeypatch.undo()
    orphan = _asked(bench)["a"]
    assert bench.approve(orphan)["status"] == "denied"
    assert _record(bench, orphan) == ("denied", "superseded")
    assert bench.requester().run_once(PRINCIPAL) == 1
    assert bench.approve(_asked(bench)["a"])["status"] == "applied"
    assert _states(bench, publication)[0] == "VERIFIED"


# ---- what the target says at the time ------------------------------------------------------


def test_a_client_that_lost_its_grant_changes_nothing(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-09: asked for while it might write, approved after it might not."""
    publication = _sealed(bench, entry("a"), entry("p/x"))
    bench.requester().run_once(PRINCIPAL)
    asked = _asked(bench)
    monkeypatch.setattr(bench.operator, "_standing_allows", lambda *_a: False)
    for path in ("a", "p"):
        answer = bench.approve(asked[path])
        assert (answer["status"], answer["reason"]) == ("failed", "denied")
    assert _visible(bench) == {}
    assert _states(bench, publication)[0] == "FAILED"
    _given_back(bench)


def test_a_directory_that_is_there_is_used_without_a_grant(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sealed(bench, entry("p/x"))
    bench.requester().run_once(PRINCIPAL)
    asked = _asked(bench)
    (bench.roots["work"] / "p").mkdir()
    monkeypatch.setattr(bench.operator, "_standing_allows", lambda *_a: False)

    def away(_path: str) -> Any:
        raise FileWorkspaceUnavailableError

    with monkeypatch.context() as gone:
        gone.setattr(bench.stores["work"], "stat", away)
        assert _refused(lambda: bench.approve(asked["p"])) == "unavailable"
    assert _parents(bench) == {"p": "pending"} and _asked(bench) == asked
    assert bench.approve(asked["p"])["status"] == "applied"
    assert _parents(bench) == {"p": "reused"}
    assert bench.approve(asked["p/x"])["reason"] == "denied"


def test_a_file_that_changed_before_the_approval_is_kept(bench: Bench) -> None:
    publication = _sealed(bench, _replacing(bench))
    bench.requester().run_once(PRINCIPAL)
    (bench.roots["work"] / "a").write_bytes(b"someone else's, and longer")
    answer = bench.approve(_asked(bench)["a"])
    assert (answer["status"], answer["reason"]) == ("failed", "external_change_detected")
    assert _visible(bench) == {"a": b"someone else's, and longer"}
    assert _states(bench, publication)[1]["a"] == ("conflict", "external_change_detected")
    assert _versions(bench) == {}
    _given_back(bench)


@pytest.mark.parametrize(
    ("kind", "outcome", "after"),
    [("directory", "reused", "pending_approval"), ("file", "externally_changed", "denied")],
)
def test_something_already_at_a_directorys_name(
    bench: Bench, kind: str, outcome: str, after: str
) -> None:
    publication = _sealed(bench, entry("p/x"))
    bench.requester().run_once(PRINCIPAL)
    asked = _asked(bench)
    there = bench.roots["work"] / "p"
    there.mkdir() if kind == "directory" else there.write_bytes(OLD)
    answer = bench.approve(asked["p"])
    assert answer["status"] == ("applied" if kind == "directory" else "failed")
    assert _parents(bench) == {"p": outcome}
    assert _states(bench, publication)[1]["p.x"][0] == after


def test_a_volume_that_fails_for_now_needs_a_new_approval(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    publication = _sealed(bench, entry("a"))
    bench.requester().run_once(PRINCIPAL)
    first = _asked(bench)["a"]

    def away(*_arguments: Any, **_more: Any) -> Any:
        raise FileWorkspaceUnavailableError

    monkeypatch.setattr(bench.stores["work"], "begin_upload", away)
    answer = bench.approve(first)
    monkeypatch.undo()
    assert (answer["status"], answer["reason"]) == ("failed", "unavailable")
    assert _states(bench, publication)[1]["a"][0] == "retryable_error"
    assert bench.requester().run_once(PRINCIPAL) == 1
    second = _asked(bench)["a"]
    assert second != first and bench.approve(second)["status"] == "applied"
    assert _states(bench, publication)[0] == "VERIFIED"
    _given_back(bench)


# ---- an operator that dies -------------------------------------------------------------------


def _restarted(bench: Bench) -> Bench:
    return Bench(bench.engine, bench.base, at=bench.at + 1)


@pytest.mark.parametrize("replaces", [False, True], ids=["create", "replace"])
@pytest.mark.parametrize("point", ["journalled", "copied", "recorded"])
def test_an_apply_that_died_before_the_target_is_asked_for_again(
    bench: Bench, point: str, replaces: bool
) -> None:
    publication = _sealed(bench, _replacing(bench) if replaces else entry("a"))
    bench.requester().run_once(PRINCIPAL)
    first = _asked(bench)["a"]
    before = _visible(bench)
    killed("approve", _child(bench, change=first, point=point))
    assert _visible(bench) == before
    for _restart in range(2):
        bench = _restarted(bench)
        bench.operator.reconcile("work")
        assert _visible(bench) == before
        assert _states(bench, publication)[1]["a"][0] == "retryable_error"
        assert _record(bench, first) == ("failed", "unavailable")
        assert bench.staged("work") == []
    assert _refused(lambda: bench.approve(first)) == "not_pending"
    assert bench.requester().run_once(PRINCIPAL) == 1
    assert bench.approve(_asked(bench)["a"])["status"] == "applied"
    assert _visible(bench) == {"a": body("a")}
    assert _states(bench, publication)[0] == "VERIFIED"
    _given_back(bench)


@pytest.mark.parametrize("replaces", [False, True], ids=["create", "replace"])
@pytest.mark.parametrize("point", ["linked", "kept", "installed", "settled"])
def test_an_apply_that_died_at_the_target_is_settled_by_what_it_left(
    bench: Bench, point: str, replaces: bool
) -> None:
    """AC-06/11: installed at most once, the old file is never lost, nothing is guessed."""
    untouched = point in {"linked", "kept"}
    if untouched and not replaces:
        pytest.skip("only a replace links anything before it touches the target")
    publication = _sealed(bench, _replacing(bench) if replaces else entry("a"))
    bench.requester().run_once(PRINCIPAL)
    change = _asked(bench)["a"]
    killed("approve", _child(bench, change=change, point=point))
    after = _visible(bench)
    assert after == {"a": OLD if untouched else body("a")}
    states = []
    for _restart in range(2):
        bench = _restarted(bench)
        bench.operator.reconcile("work")
        assert _visible(bench) == after
        states.append((_states(bench, publication), _record(bench, change)))
    assert states[0] == states[1]
    (state, items), record = states[0]
    if point == "settled":
        assert (state, items["a"], record) == ("VERIFIED", ("verified", None), ("applied", None))
    else:
        assert items["a"][0] != "verified"
        assert state != "VERIFIED"
    if untouched:  # every link it made is taken back
        assert items["a"][0] == "retryable_error"
        assert _versions(bench) == {}
        assert (bench.roots["work"] / "a").stat().st_nlink == 1
    (attempt,) = bench.rows("file_publication_attempts")
    if replaces and not untouched:
        kept = attempt_preimage_id(attempt["attempt_id"])
        assert _versions(bench)[kept] == OLD
        assert kept in {row["version_id"] for row in bench.rows("file_workspace_versions")}
    assert bench.staged("work") == []


def test_an_old_file_a_dead_apply_moved_out_is_put_back(bench: Bench) -> None:
    """Where names cannot be exchanged, `files-reconcile` ends the time without a file."""
    publication = _sealed(bench, _replacing(bench))
    bench.requester().run_once(PRINCIPAL)
    first = _asked(bench)["a"]
    killed("approve", _child(bench, change=first, point="gap"))
    assert _visible(bench) == {}
    for _restart in range(2):
        bench = _restarted(bench)
        bench.operator.reconcile("work")
        assert _visible(bench) == {"a": OLD}
        assert _states(bench, publication)[1]["a"][0] == "retryable_error"
        assert _versions(bench) == {}
        assert (bench.roots["work"] / "a").stat().st_nlink == 1
    # The moves changed the file's version token, so the next try is a conflict.
    bench.requester().run_once(PRINCIPAL)
    for change in _asked(bench).values():
        assert bench.approve(change)["reason"] == "external_change_detected"
    assert _visible(bench) == {"a": OLD}
    assert _states(bench, publication)[1]["a"] == ("conflict", "external_change_detected")


def test_a_file_that_was_just_linked_is_found_installed(bench: Bench) -> None:
    publication = _sealed(bench, entry("a"))
    bench.requester().run_once(PRINCIPAL)
    change = _asked(bench)["a"]
    killed("approve", _child(bench, change=change, point="linked"))
    assert _visible(bench) == {"a": body("a")}
    bench.operator.reconcile("work")
    assert _states(bench, publication)[1]["a"][0] in {"verified", "applied_unverified"}
    assert bench.requester().run_once(PRINCIPAL) == 0  # not asked for again


def test_an_old_file_that_only_history_still_has_is_not_taken_back(bench: Bench) -> None:
    """Someone removed it from its path after the death: the preimage is its only copy."""
    publication = _sealed(bench, _replacing(bench))
    bench.requester().run_once(PRINCIPAL)
    change = _asked(bench)["a"]
    killed("approve", _child(bench, change=change, point="kept"))
    (bench.roots["work"] / "a").unlink()
    bench.operator.reconcile("work")
    assert _states(bench, publication)[1]["a"][0] == "indeterminate"
    assert OLD in _versions(bench).values()


@pytest.mark.parametrize(
    "point", ["ledger-approved-directory", "approved-directory", "made", "settled-directory"]
)
def test_a_directory_approval_that_died_is_finished(bench: Bench, point: str) -> None:
    publication = _sealed(bench, entry("p/x"))
    bench.requester().run_once(PRINCIPAL)
    asked = _asked(bench)
    killed("approve", _child(bench, change=asked["p"], point=point))
    for _restart in range(2):
        bench = _restarted(bench)
        bench.operator.reconcile("work")
        assert (bench.roots["work"] / "p").is_dir()
        assert _record(bench, asked["p"]) == ("applied", None)
    assert _parents(bench)["p"] in {"created", "reused"}
    assert bench.approve(asked["p/x"])["status"] == "applied"
    assert _states(bench, publication)[0] == "VERIFIED"


@pytest.mark.parametrize("status", [FilePendingStatus.PENDING, FilePendingStatus.APPLYING])
def test_an_operator_still_at_work_is_left_alone(bench: Bench, status: FilePendingStatus) -> None:
    """Its database session may be gone while it copies: it still holds the staged file."""
    publication = _sealed(bench, entry("a"))
    bench.requester().run_once(PRINCIPAL)
    change_id = _asked(bench)["a"]
    decisions = PublicationApprovals(ledger=bench.ledger, clock=bench.now)
    change = bench.pending.get(change_id)
    assert change is not None and change.staged_upload_id is not None
    decisions.start(change)
    bench.pending.replace(replace(change, status=status))
    other = _restarted(bench)
    with bench.stores["state"].exclusive_upload(change.staged_upload_id):
        other.operator.reconcile("work")
        assert _states(bench, publication)[1]["a"] == ("applying", None)
        assert _refused(lambda: other.approve(change_id)) in {"interrupted", "not_pending"}
    other.operator.reconcile("work")
    assert _states(bench, publication)[1]["a"][0] != "applying"


@pytest.mark.parametrize("replaces", [False, True], ids=["create", "replace"])
def test_an_operator_that_finished_after_its_record_was_listed_is_believed(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, replaces: bool
) -> None:
    """The record is read again under the staged file: `pending` was true when it was listed."""
    publication = _sealed(bench, _replacing(bench) if replaces else entry("a"))
    bench.requester().run_once(PRINCIPAL)
    change = bench.pending.get(_asked(bench)["a"])
    assert change is not None and change.staged_upload_id is not None
    first = PublicationApprovals(ledger=bench.ledger, clock=bench.now)
    attempt = first.start(change)  # its session, and with it the workspace's lock, is gone
    other = _restarted(bench)
    real, late = other.ledger.unresolved, []

    def meanwhile(*arguments: Any, **more: Any) -> Any:
        (space,) = [each for each in bench.spaces if each.workspace_id == "work"]
        context: Any = _Context(space, None, bench.now())  # type: ignore[arg-type]
        with bench.stores["state"].exclusive_upload(str(change.staged_upload_id)):
            ended = bench.operator._apply_bound(
                context, bench.stores["work"], change, attempt.start
            )
            with pytest.raises(StalePublicationLease):
                first.settle(change, attempt, ended.outcome)
        late.append(ended.outcome.outcome)
        return real(*arguments, **more)

    monkeypatch.setattr(other.ledger, "unresolved", meanwhile)
    other.operator.reconcile("work")
    assert late == [AttemptOutcome.VERIFIED]
    assert _visible(bench) == {"a": body("a")}
    state, record = _states(bench, publication)[1]["a"][0], _record(bench, change.pending_change_id)
    if replaces:
        assert state in {"verified", "applied_unverified"} and record == ("applied", None)
    else:  # a finished create leaves no name that says whose file it is
        assert (state, record) == ("indeterminate", ("applying", UncertainInstall.INDETERMINATE))
    assert other.requester().run_once(PRINCIPAL) == 0
    if replaces:
        assert set(_versions(bench)) == {
            row["version_id"] for row in bench.rows("file_workspace_versions")
        }


@pytest.mark.parametrize("path", ["p", "forged"])
def test_a_record_that_says_applying_approves_nothing(bench: Bench, path: str) -> None:
    """Only the ledger, which an approval writes first, says that there was one."""
    publication = _sealed(bench, entry("p/x"), entry("a"))
    bench.requester().run_once(PRINCIPAL)
    asked = _asked(bench)
    for name, to in (("p", path), ("a", "a")):
        change = bench.pending.get(asked[name])
        assert change is not None
        bench.pending.replace(
            replace(
                change,
                status=FilePendingStatus.APPLYING,
                arguments={**change.arguments, "path": to},
            )
        )
    for _again in range(2):
        bench.operator.reconcile("work")
        assert _visible(bench) == {}
    assert _parents(bench) == {"p": "denied"}
    state, items = _states(bench, publication)
    assert (state, items["a"]) == ("FAILED", ("denied", "approval_denied"))
    assert items["p.x"][1] == "parent_unsatisfied"
    assert _asked(bench) == {}


def test_recovery_goes_to_the_ledgers_path(bench: Bench) -> None:
    """A record altered after the approval names no other place."""
    _sealed(bench, entry("p/x"), entry("a"))
    bench.requester().run_once(PRINCIPAL)
    asked = _asked(bench)
    killed("approve", _child(bench, change=asked["p"], point="approved-directory"))

    def altered(name: str) -> None:
        change = bench.pending.get(asked[name])
        assert change is not None
        bench.pending.replace(replace(change, arguments={**change.arguments, "path": "forged"}))

    altered("p")
    bench.operator.reconcile("work")
    assert _visible(bench) == {"p": None}
    killed("approve", _child(bench, change=asked["a"], point="linked"))
    altered("a")
    bench.operator.reconcile("work")
    (item,) = bench.rows("file_publication_items", where="item_id = 'a'")
    # Its staged name is still there and proves the file at the ledger's path. At the
    # forged one there is nothing, which would be `indeterminate`.
    assert item["state"] == "verified"


def _displaced(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> tuple[str, str]:
    """A replace that took out another writer's file: conflict, and its space is kept."""
    publication = _sealed(bench, _replacing(bench))
    bench.requester().run_once(PRINCIPAL)
    change_id, target = _asked(bench)["a"], bench.roots["work"] / "a"
    real = store_module._rename_at
    intruded: list[bool] = []

    def raced(*arguments: Any) -> Any:
        # Before the first rename that touches the path: the exchange, or the move out.
        if "a" in arguments and not intruded:
            intruded.append(True)
            other = target.with_name("other")
            other.write_bytes(b"another writer")
            other.rename(target)
        return real(*arguments)

    monkeypatch.setattr(store_module, "_rename_at", raced)
    answer = bench.approve(change_id)
    monkeypatch.undo()
    assert (answer["status"], answer["reason"]) == ("failed", ExternalChangeDisplaced.CODE)
    return publication, change_id


def _close(bench: Bench, change_id: str) -> dict[str, Any]:
    change = bench.pending.get(change_id)
    assert change is not None
    return bench.operator.close_unknown("work", change_id, pending_binding(change))


def test_another_writers_file_is_history_and_its_space_is_kept_until_someone_looked(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    publication, change_id = _displaced(bench, monkeypatch)
    assert _states(bench, publication)[1]["a"] == ("conflict", ExternalChangeDisplaced.CODE)
    kept = _versions(bench)
    assert sorted(kept.values()) == sorted([OLD, b"another writer"])
    assert set(kept) == {row["version_id"] for row in bench.rows("file_workspace_versions")}
    bench.ledger.sweep(PRINCIPAL)
    assert "retained" in bench.space() and bench.staged("state") != []

    assert _refused(lambda: bench.operator.close_unknown("work", change_id, "0" * 64)) == (
        "binding_mismatch"
    )
    before = _visible(bench)
    assert _close(bench, change_id)["reason"] == ExternalChangeDisplaced.CODE
    assert not {"held", "retained"} & set(bench.space())
    assert bench.staged("state") == bench.staged("work") == []
    assert (_visible(bench), _versions(bench)) == (before, kept)
    assert _states(bench, publication)[1]["a"] == ("conflict", ExternalChangeDisplaced.CODE)
    assert _refused(lambda: _close(bench, change_id)) == "nothing_kept"


def test_an_unknown_outcome_stays_listed_until_someone_closes_it(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    publication = _sealed(bench, entry("a"))
    bench.requester().run_once(PRINCIPAL)
    change_id = _asked(bench)["a"]

    def unknown(*_arguments: Any, **_more: Any) -> Any:
        raise UncertainInstall(UncertainInstall.INDETERMINATE)

    monkeypatch.setattr(bench.stores["work"], "publish_upload", unknown)
    assert bench.approve(change_id)["status"] == "applying"
    monkeypatch.undo()
    assert _states(bench, publication)[1]["a"][0] == "indeterminate"
    for _again in range(2):
        bench.operator.reconcile("work")
        bench.ledger.sweep(PRINCIPAL)
        assert [each["pending_change_id"] for each in bench.operator.list_pending("work")] == [
            change_id
        ]
        assert bench.staged("work") != [] and bench.staged("state") != []
    closed = _close(bench, change_id)
    assert (closed["status"], closed["reason"]) == ("failed", UncertainInstall.INDETERMINATE)
    assert bench.operator.list_pending("work") == []
    assert _states(bench, publication)[1]["a"][0] == "indeterminate"  # still nobody knows
    assert bench.staged("state") == bench.staged("work") == []
    assert not {"held", "retained"} & set(bench.space())


def test_a_close_that_died_before_its_record_moved_is_finished(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sealed(bench, entry("a"))
    bench.requester().run_once(PRINCIPAL)
    change_id = _asked(bench)["a"]

    def unknown(*_arguments: Any, **_more: Any) -> Any:
        raise UncertainInstall(UncertainInstall.INDETERMINATE)

    monkeypatch.setattr(bench.stores["work"], "publish_upload", unknown)
    bench.approve(change_id)
    monkeypatch.undo()
    change = bench.pending.get(change_id)
    assert change is not None and change.staged_upload_id is not None
    with bench.stores["state"].exclusive_upload(change.staged_upload_id):
        assert _refused(lambda: _close(bench, change_id)) == "busy"
    assert "retained" in bench.space()
    # The ledger's part commits, and the operator dies.
    PublicationApprovals(ledger=bench.ledger, clock=bench.now).close(change, bench.stores["work"])
    assert _record(bench, change_id) == ("applying", UncertainInstall.INDETERMINATE)
    assert _close(bench, change_id)["status"] == "failed"
    assert _asked(bench) == {}
    assert _refused(lambda: _close(bench, change_id)) == "nothing_kept"


def test_a_close_says_what_the_ledger_knows_already(bench: Bench) -> None:
    """Settled as installed but unproved, and then the operator died: that is no failure."""
    publication = _sealed(bench, entry("a"))
    bench.requester().run_once(PRINCIPAL)
    change = bench.pending.get(_asked(bench)["a"])
    assert change is not None
    decisions = PublicationApprovals(ledger=bench.ledger, clock=bench.now)
    decisions.settle(change, decisions.start(change), InstallOutcome(AttemptOutcome.UNVERIFIED))
    bench.pending.replace(
        replace(change, status=FilePendingStatus.APPLYING, result={COPY_VERSION: "fv1_" + "0" * 64})
    )
    assert _refused(lambda: _close(bench, change.pending_change_id)) == "outcome_changed"
    assert "retained" in bench.space()
    closed = _close(bench, change.pending_change_id)
    assert (closed["status"], set(closed["result"])) == ("applied", {"observation"})
    assert _states(bench, publication)[1]["a"][0] == "applied_unverified"
    assert not {"held", "retained"} & set(bench.space())


def test_only_an_unproved_file_can_be_closed(bench: Bench) -> None:
    _sealed(bench, entry("a"), entry("p/x"))
    bench.requester().run_once(PRINCIPAL)
    asked = _asked(bench)
    for path in ("a", "p"):
        assert _refused(lambda path=path: _close(bench, asked[path])) == "not_unknown"
    bench.approve(asked["a"])
    assert _refused(lambda: _close(bench, asked["a"])) == "not_unknown"


# ---- one workspace among others ---------------------------------------------------------------


def test_a_publication_that_cannot_be_worked_on_holds_up_no_other_workspace(bench: Bench) -> None:
    """The direct worker and the requester each leave the other's alone."""
    direct = bench.sealed(["d"], request_key=key(1))
    work = _sealed(bench, entry("a"))
    assert bench.requester().run_once(PRINCIPAL) == 1
    assert _states(bench, direct)[0] == "SEALED"
    assert bench.worker().run_once(PRINCIPAL) == direct
    assert _states(bench, direct)[0] == "VERIFIED"
    assert _states(bench, work)[0] == "AWAITING_APPROVAL"


def test_a_cancel_between_requests_ends_the_pass_quietly(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    publication = _sealed(bench, entry("a"), entry("b"))
    real, linked = bench.ledger.link_pending, []

    def then_cancelled(*arguments: Any, **more: Any) -> Any:
        answer = real(*arguments, **more)
        linked.append(arguments[1])
        with suppress(Exception):
            bench.ledger.cancel(CREATOR, publication)
        return answer

    monkeypatch.setattr(bench.ledger, "link_pending", then_cancelled)
    bench.requester().run_once(PRINCIPAL)
    monkeypatch.undo()
    assert len(linked) == 1
    assert _states(bench, publication)[0] == "CANCELLED"
    bench.requester().run_once(PRINCIPAL)
    assert _asked(bench) == {}
    _given_back(bench)


def test_the_workspace_is_given_back_between_batches(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every other write there waits for that lock, and gives up after 30 s."""
    monkeypatch.setattr(approval_module, "_BATCH", 2)
    _sealed(bench, *(entry(f"f{number}") for number in range(5)))
    seen: list[str] = []
    lock, link = SqlFileWorkspaceRepository.lock_workspace, bench.ledger.link_pending

    def locked(rows: Any, workspace_id: str) -> None:
        lock(rows, workspace_id)
        seen.append("|")

    def linked(*arguments: Any, **more: Any) -> Any:
        seen.append("a")
        return link(*arguments, **more)

    monkeypatch.setattr(SqlFileWorkspaceRepository, "lock_workspace", locked)
    monkeypatch.setattr(bench.ledger, "link_pending", linked)
    assert bench.requester().run_once(PRINCIPAL) == 5
    assert "".join(seen).rstrip("|") == "|aa|aa|a"
    assert len(_asked(bench)) == 5


@pytest.mark.parametrize("why", ["expired", "cancelled"])
@pytest.mark.parametrize("who", ["requester", "list", "reconcile"])
def test_requests_that_end_together_are_closed_in_batches(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, who: str, why: str
) -> None:
    """The lock is given back between batches, and each reads the publication, not each file."""
    monkeypatch.setattr(approval_module, "_BATCH", 2)
    publication = _sealed(bench, *(entry(f"f{number}") for number in range(5)))
    bench.requester().run_once(PRINCIPAL)
    if why == "expired":
        bench.at += 901
    else:
        bench.ledger.cancel(CREATOR, publication)
    seen: list[str] = []
    lock, decide = SqlFileWorkspaceRepository.lock_workspace, approval_module.decide_change

    def locked(rows: Any, workspace_id: str) -> None:
        lock(rows, workspace_id)
        seen.append("|")

    def decided(*arguments: Any, **more: Any) -> Any:
        seen.append("c")
        return decide(*arguments, **more)

    monkeypatch.setattr(SqlFileWorkspaceRepository, "lock_workspace", locked)
    monkeypatch.setattr(approval_module, "decide_change", decided)
    if who == "requester":
        bench.requester().run_once(PRINCIPAL)
    elif who == "list":
        assert bench.operator.list_pending("work") == []
    else:
        bench.operator.reconcile("work")
    assert "".join(seen).strip("|") == "cc|cc|c"
    assert _asked(bench) == {}
    assert _states(bench, publication)[0] == ("FAILED" if why == "expired" else "CANCELLED")


@pytest.mark.parametrize("decision", ["approve", "deny"])
def test_the_request_that_is_decided_is_never_left_to_a_later_batch(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, decision: str
) -> None:
    monkeypatch.setattr(approval_module, "_BATCH", 1)
    publication = _sealed(bench, *(entry(f"f{number}") for number in range(4)))
    bench.requester().run_once(PRINCIPAL)
    asked = _asked(bench)
    bench.at += 901
    for change_id in reversed(asked.values()):
        if _record(bench, change_id)[0] != "pending":
            continue
        if decision == "approve":
            assert bench.approve(change_id)["status"] == "expired"
        else:
            assert bench.operator.deny("work", change_id)["status"] == "expired"
    # Ended by its time, not by a decision that came too late.
    assert set(_states(bench, publication)[1].values()) == {("expired", "approval_expired")}
    assert _visible(bench) == {}


def test_waiting_requests_cost_one_look_at_their_publication(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sealed(bench, *(entry(f"f{number}") for number in range(5)))
    bench.requester().run_once(PRINCIPAL)
    looks: list[Any] = []
    look = bench.ledger.look
    monkeypatch.setattr(bench.ledger, "look", lambda *names: looks.append(names) or look(*names))
    assert len(bench.operator.list_pending("work")) == 5
    assert len(looks) == 1


def test_the_requester_obeys_a_stop_between_batches(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(approval_module, "_BATCH", 2)
    _sealed(bench, *(entry(f"f{number}") for number in range(5)))
    looked: list[int] = []

    def stopping() -> bool:
        looked.append(1)
        return len(looked) > 1

    assert bench.requester(stopping=stopping).run_once(PRINCIPAL) == 2
    assert bench.requester().run_once(PRINCIPAL) == 3


def test_a_copy_that_was_not_removed_goes_with_the_next_recovery(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its record is closed, so only the volume still tells of it. An unproved one stays."""
    publication = _sealed(bench, entry("a"), entry("b"))
    bench.requester().run_once(PRINCIPAL)
    asked, store = _asked(bench), bench.stores["work"]
    refused = {"a": FileWorkspaceUnavailableError(), "b": UncertainInstall("INDETERMINATE")}

    def fails(_upload: str, path: str, **_more: Any) -> Any:
        raise refused[path]

    with monkeypatch.context() as broken:
        broken.setattr(store, "publish_upload", fails)
        broken.setattr(store, "discard_upload", lambda _upload: False)
        bench.approve(asked["a"])
        bench.approve(asked["b"])
    assert _states(bench, publication)[1]["a"][0] == "retryable_error"
    assert len(bench.staged("work")) == 2
    (bench.roots["work"] / ".my-pa/staging" / ("fwupl_" + "0" * 32)).write_bytes(b"not ours")
    bench.operator.reconcile("work")
    unproved = bench.rows("file_publication_attempts", where="item_id = 'b'")[0]["attempt_id"]
    left = {name.removesuffix(".publication") for name in bench.staged("work")}
    assert left == {attempt_upload_id(unproved), "fwupl_" + "0" * 32}


@pytest.mark.parametrize("status", [FilePendingStatus.PENDING, FilePendingStatus.APPLYING])
def test_a_request_that_runs_out_while_it_is_applied_keeps_its_record(
    bench: Bench, status: FilePendingStatus
) -> None:
    """Without the record nothing would lead back to the item, and it would never settle."""
    publication = _sealed(bench, entry("a"))
    bench.requester().run_once(PRINCIPAL)
    change_id = _asked(bench)["a"]
    change = bench.pending.get(change_id)
    assert change is not None and change.staged_upload_id is not None
    begun = PublicationApprovals(ledger=bench.ledger, clock=bench.now).start(change)
    assert begun.start.attempt_id is not None
    copy = attempt_upload_id(begun.start.attempt_id)
    staging = bench.roots["work"] / ".my-pa/staging"
    staging.mkdir(parents=True, exist_ok=True)
    (staging / copy).write_bytes(b"half of it")
    bench.pending.replace(replace(change, status=status))
    other = _restarted(bench)
    other.at += 901
    with bench.stores["state"].exclusive_upload(change.staged_upload_id):
        assert _refused(lambda: other.approve(change_id)) in {"interrupted", "not_pending"}
        assert _record(other, change_id) == (status.value, None)
        assert other.staged("work") == [copy]  # it is still being written
    other.operator.reconcile("work")
    # The record that names no copy, though it says one was made, proves nothing.
    settled = "retryable_error" if status is FilePendingStatus.PENDING else "indeterminate"
    assert _states(other, publication)[1]["a"][0] == settled


def test_an_approved_directory_that_cannot_be_made_yet_outlives_its_request(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sealed(bench, entry("p/x"))
    bench.requester().run_once(PRINCIPAL)
    change_id = _asked(bench)["p"]
    killed("approve", _child(bench, change=change_id, point="ledger-approved-directory"))
    other = _restarted(bench)
    other.at += 901

    def away(*_arguments: Any, **_more: Any) -> Any:
        raise FileWorkspaceUnavailableError

    with monkeypatch.context() as broken:
        broken.setattr(other.stores["work"], "mkdir", away)
        assert _refused(lambda: other.approve(change_id)) == "interrupted"
    other.operator.reconcile("work")
    assert _parents(other) == {"p": "created"}


def test_a_close_never_ends_what_it_has_just_found(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whoever closes an unproved outcome has seen it first."""
    publication = _sealed(bench, entry("a"))
    bench.requester().run_once(PRINCIPAL)
    change_id = _asked(bench)["a"]
    killed("approve", _child(bench, change=change_id, point="recorded"))

    def unknown(*_arguments: Any, **_more: Any) -> Any:
        raise UncertainInstall(UncertainInstall.INDETERMINATE)

    with monkeypatch.context() as unproved:
        unproved.setattr(bench.stores["work"], "recover_upload", unknown)
        unproved.setattr(bench.stores["work"], "upload_digest", unknown)
        unproved.setattr(approval_module, "FilesRefusal", (FilesRefusal, UncertainInstall))
        assert _refused(lambda: _close(bench, change_id)) == "outcome_changed"
    assert _states(bench, publication)[1]["a"][0] == "indeterminate"
    assert bench.staged("work") != [] and "retained" in bench.space()
    assert _close(bench, change_id)["status"] == "failed"
    assert bench.staged("work") == []

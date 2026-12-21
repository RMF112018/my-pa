"""A publication-bound replacement never displaces the current file (BWFP R04, F05).

Real store, real pending-change store, real approval operator; two dispatch
adapters stand in for the absent publication dispatcher (see the harness). Run
over disposable mounts with `BWFP_LINK_VOLUMES` and `BWFP_NOLINK_VOLUMES`.
"""

from __future__ import annotations

import errno
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from tests.security.files_publication_guard_harness import (
    ORIGINAL,
    REPLACEMENT,
    Watcher,
    World,
    binding,
    emit,
    identity,
    recorded,
)

from my_pa.application.file_workspace import pending_binding
from my_pa.application.file_workspace_approval import ApprovalRefused
from my_pa.domain.files.publication import PublicationBinding, settle

REFUSED = "UNSUPPORTED_REPLACEMENT_STRATEGY"
DISPLACED = "rename<original"
MODES = ("direct", "approval")
LINK_ERRNOS = sorted({errno.EPERM, errno.EMLINK, errno.ENOTSUP, errno.EOPNOTSUPP})


def volumes(variable: str) -> list[Any]:
    pairs = [item.split("=", 1) for item in os.environ.get(variable, "").split(",") if item]
    return [pytest.param(Path(path), id=name) for name, path in pairs]


LINKING = volumes("BWFP_LINK_VOLUMES") or [pytest.param(None, id="tmp-not-a-mount")]
NOT_LINKING = volumes("BWFP_NOLINK_VOLUMES") or [
    pytest.param(None, id="none", marks=pytest.mark.skip(reason="no volume without hard links"))
]


def _world(volume: Path | None, tmp_path: Path) -> Iterator[World]:
    base = tmp_path if volume is None else Path(tempfile.mkdtemp(prefix="w-", dir=volume))
    world = World(base, tmp_path)
    yield world
    if world.target.exists() and hasattr(os, "chflags"):
        os.chflags(world.target, 0)
    if volume is not None:
        shutil.rmtree(base, ignore_errors=True)


@pytest.fixture(params=LINKING)
def world(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[World]:
    yield from _world(request.param, tmp_path)


@pytest.fixture(params=NOT_LINKING)
def linkless(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[World]:
    yield from _world(request.param, tmp_path)


@pytest.fixture
def evidence(request: pytest.FixtureRequest) -> Callable[..., None]:
    def write(world: World, cause: str, **facts: Any) -> None:  # noqa: ANN401
        emit(
            {
                "test": request.node.name,
                "dev": world.root.stat().st_dev,
                "cause": cause,
                "attempt_id": "attempt-1",
                "history_rows": len(world.rows.versions),
                "preserved": len(world.preserved),
                **facts,
            }
        )

    return write


def _untouched(world: World, before: dict[str, Any]) -> None:
    """Same inode, link count, bytes and `ctime`: nothing linked, moved or unlinked it."""
    assert identity(world.target) == before
    assert before["bound"] and world.preserved == [] and world.rows.versions == {}


# ---- controls: the instruments see what the guard must prevent --------------------------


def test_the_recorder_and_the_watcher_detect_a_deliberate_displacement(
    world: World, evidence: Callable[..., None]
) -> None:
    world.original()
    descriptor = os.open(world.root, os.O_RDONLY)
    try:
        with recorded(world.root, "f") as calls, Watcher(world.target) as watcher:
            os.rename("f", "elsewhere", src_dir_fd=descriptor, dst_dir_fd=descriptor)
            time.sleep(0.02)
            os.rename("elsewhere", "f", src_dir_fd=descriptor, dst_dir_fd=descriptor)
            os.unlink("f", dir_fd=descriptor)
    finally:
        os.close(descriptor)
    assert calls.sequence == [DISPLACED, "rename>original", "unlink<original"]
    assert len(calls.mutations) == 3 and watcher.absent > 0
    evidence(world, "control", ops=calls.sequence, absent_samples=watcher.absent)


@pytest.mark.parametrize("code", LINK_ERRNOS, ids=lambda code: errno.errorcode[code])
@pytest.mark.parametrize("mode", MODES)
def test_the_standalone_fallback_displaces_the_original(
    world: World, evidence: Callable[..., None], mode: str, code: int
) -> None:
    """The existing behavior, unchanged: moved away first, and briefly absent."""
    before_version = world.original()
    before = identity(world.target)
    dispatch = world.apply(mode, before_version, None)
    pause = {"rename-original": 0.02}
    with (
        recorded(
            world.root, "f", fail_link=code, after=lambda event: time.sleep(pause.get(event, 0))
        ) as calls,
        Watcher(world.target) as watcher,
    ):
        outcome = dispatch()
    assert outcome["status"] == "applied"
    assert calls.sequence.index(DISPLACED) < calls.sequence.index("rename>original")
    assert watcher.absent > 0
    assert world.target.read_bytes() == REPLACEMENT
    assert len(world.preserved) == len(world.rows.versions) == 1
    evidence(world, "injected", errno=errno.errorcode[code], mode=mode, outcome=outcome["status"],
             before=before, after=identity(world.target), ops=calls.sequence,
             absent_samples=watcher.absent)  # fmt: skip


# ---- the guard ------------------------------------------------------------------------


@pytest.mark.parametrize("code", LINK_ERRNOS, ids=lambda code: errno.errorcode[code])
@pytest.mark.parametrize("mode", MODES)
def test_a_link_refused_after_a_passing_preflight_leaves_the_original_bound(
    world: World, evidence: Callable[..., None], mode: str, code: int
) -> None:
    version = world.original()
    assert world.preflight() is None
    before = identity(world.target)
    dispatch = world.apply(mode, version, binding())
    pause = {"link-refused": 0.02}
    with (
        recorded(
            world.root, "f", fail_link=code, after=lambda event: time.sleep(pause.get(event, 0))
        ) as calls,
        Watcher(world.target) as watcher,
    ):
        outcome = dispatch()
    assert (outcome["status"], outcome["reason"]) == ("failed", REFUSED)
    assert "result" not in outcome and "version" not in outcome
    # The guard was reached at the real preimage link, not at a check before it.
    assert f"link<original:{errno.errorcode[code]}" in calls.sequence
    assert calls.mutations == []
    assert watcher.samples > 0 and watcher.absent == 0
    _untouched(world, before)
    evidence(world, "injected", errno=errno.errorcode[code], mode=mode, outcome=outcome["reason"],
             before=before, after=identity(world.target), ops=calls.sequence,
             samples=watcher.samples, absent_samples=watcher.absent)  # fmt: skip


@pytest.mark.skipif(not hasattr(os, "chflags"), reason="no immutable flag to set")
@pytest.mark.parametrize("mode", MODES)
def test_an_immutable_original_refuses_the_link_naturally(
    world: World, evidence: Callable[..., None], mode: str
) -> None:
    """Natural `EPERM` after a passing preflight: the volume links, this file does not."""
    world.original()
    os.chflags(world.target, stat.UF_IMMUTABLE)
    version = world.store.stat("f").version
    assert world.preflight() is None
    before = identity(world.target)
    dispatch = world.apply(mode, version, binding())
    with recorded(world.root, "f") as calls:
        outcome = dispatch()
    assert outcome["reason"] == REFUSED
    assert "link<original:EPERM" in calls.sequence and calls.mutations == []
    _untouched(world, before)
    evidence(world, "natural", errno="EPERM", mode=mode, outcome=outcome["reason"],
             before=before, after=identity(world.target), ops=calls.sequence)  # fmt: skip


@pytest.mark.parametrize("mode", MODES)
def test_a_volume_without_hard_links_refuses_naturally(
    linkless: World, evidence: Callable[..., None], mode: str
) -> None:
    version = linkless.original()
    assert linkless.preflight() == "ENOTSUP"  # a begin preflight would have refused already
    before = identity(linkless.target)
    dispatch = linkless.apply(mode, version, binding())
    with recorded(linkless.root, "f") as calls, Watcher(linkless.target) as watcher:
        outcome = dispatch()
    assert outcome["reason"] == REFUSED
    assert "link<original:ENOTSUP" in calls.sequence and calls.mutations == []
    assert watcher.absent == 0
    _untouched(linkless, before)
    evidence(linkless, "natural", errno="ENOTSUP", mode=mode, outcome=outcome["reason"],
             before=before, after=identity(linkless.target), ops=calls.sequence,
             samples=watcher.samples, absent_samples=watcher.absent)  # fmt: skip


@pytest.mark.parametrize("mode", MODES)
def test_a_volume_without_hard_links_still_serves_standalone_and_creates(
    linkless: World, evidence: Callable[..., None], mode: str
) -> None:
    version = linkless.original()
    with recorded(linkless.root, "f") as calls:
        outcome = linkless.apply(mode, version, None)()
    assert outcome["status"] == "applied" and DISPLACED in calls.sequence
    created = linkless.apply(mode, None, binding("create_exclusive_v1"), path="new")()
    assert created["status"] == "applied"
    again = linkless.apply(mode, None, binding("create_exclusive_v1"), path="new")()
    assert again["reason"] == "exists"
    evidence(linkless, "natural", errno="ENOTSUP", mode=mode, outcome="applied",
             ops=calls.sequence, note="standalone displaced; create used rename")  # fmt: skip


def test_the_link_count_limit_is_met_before_the_preimage_link(
    world: World, evidence: Callable[..., None]
) -> None:
    """Natural `EMLINK` needs a file at its link limit, which the store never replaces."""
    if world.root.stat().st_dev == Path(tempfile.gettempdir()).stat().st_dev:
        pytest.skip("only on a disposable volume")
    world.original()
    limit = os.pathconf(world.root, "PC_LINK_MAX")
    names = world.root / "names"
    names.mkdir()
    reached: int | None = None
    made = 0
    for made in range(limit + 1):
        try:
            os.link(world.target, names / str(made))
        except OSError as error:
            reached = error.errno
            break
    # HFS+ refuses at its limit; APFS states 32,767 and does not enforce it here.
    assert (reached, made) in ((errno.EMLINK, limit - 1), (None, limit))
    before = identity(world.target)
    with recorded(world.root, "f") as calls:
        outcome = world.direct(world.store.stat("f").version, binding())
    assert outcome["reason"] == "unsupported_entry"
    assert not any(event["original_is_source"] for event in calls.events)
    _untouched(world, before)
    evidence(world, "natural", errno="EMLINK" if reached else None, links=made, mode="direct",
             outcome=outcome["reason"], before=before, after=identity(world.target),
             ops=calls.sequence)  # fmt: skip


@pytest.mark.parametrize(
    ("strategy", "cause"),
    [
        (None, "strategy_missing"),
        ("", "strategy_unknown"),
        ("preserve_by_link_v0", "strategy_unknown"),
        ("displace_then_rename_v1", "strategy_unknown"),
        ("PRESERVE_BY_LINK_V1", "strategy_unknown"),
        (["preserve_by_link_v1"], "strategy_unknown"),
        ("create_exclusive_v1", "strategy_mismatch"),
    ],
)
@pytest.mark.parametrize("mode", MODES)
def test_a_missing_stale_or_unsupported_strategy_is_refused_before_any_call(
    world: World, evidence: Callable[..., None], mode: str, strategy: object, cause: str
) -> None:
    """On a volume where the replacement would have succeeded."""
    version = world.original()
    before = identity(world.target)
    dispatch = world.apply(mode, version, binding(strategy))
    with recorded(world.root, "f") as calls:
        outcome = dispatch()
    assert outcome["reason"] == REFUSED
    assert not any(
        event["original_is_source"] or event["original_is_destination"] for event in calls.events
    )
    _untouched(world, before)
    evidence(world, "record", strategy=str(strategy), refusal=cause, mode=mode,
             outcome=outcome["reason"], ops=calls.sequence)  # fmt: skip


@pytest.mark.parametrize("damaged", [None, [], {}, "publication", {"publication_id": "fwpub_x"}])
def test_a_damaged_pending_binding_is_refused_and_never_standalone(
    world: World, evidence: Callable[..., None], damaged: object
) -> None:
    version = world.original()
    before = identity(world.target)
    change = world.pend(version, damaged)
    with recorded(world.root, "f") as calls:
        assert world.approve(change)["reason"] == REFUSED
    assert calls.mutations == []
    _untouched(world, before)
    evidence(world, "record", mode="approval", outcome=REFUSED, ops=calls.sequence)


def test_a_strategy_changed_after_review_fails_the_approval_digest(world: World) -> None:
    version = world.original()
    before = identity(world.target)
    change_id = world.pend(version, binding())
    change = world.pending.get(change_id)
    assert change is not None
    reviewed = pending_binding(change)
    for arguments in (
        {"path": "f", "expected_version": version},  # stripped to a standalone write
        {**change.arguments, "publication": binding("create_exclusive_v1").as_arguments()},
    ):
        world.pending.replace(replace(change, arguments=arguments))
        with pytest.raises(ApprovalRefused) as caught:
            world.operator.approve("work", change_id, reviewed)
        assert caught.value.reason == "binding_mismatch"
        _untouched(world, before)


# ---- ordinary classifications -------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        (errno.EIO, "unavailable"),
        (errno.EACCES, "unavailable"),
        (errno.EXDEV, "unavailable"),
        (errno.ENOSPC, "quota"),
        (errno.EEXIST, "exists"),
    ],
    ids=["EIO", "EACCES", "EXDEV", "ENOSPC", "EEXIST"],
)
@pytest.mark.parametrize("bound", [True, False], ids=["publication", "standalone"])
@pytest.mark.parametrize("mode", MODES)
def test_an_ordinary_link_failure_keeps_its_class(
    world: World, evidence: Callable[..., None], mode: str, bound: bool, code: int, reason: str
) -> None:
    version = world.original()
    before = identity(world.target)
    dispatch = world.apply(mode, version, binding() if bound else None)
    with recorded(world.root, "f", fail_link=code) as calls:
        outcome = dispatch()
    assert outcome["reason"] == reason and calls.mutations == []
    _untouched(world, before)
    evidence(world, "injected", errno=errno.errorcode[code], mode=mode, bound=bound,
             outcome=reason, ops=calls.sequence)  # fmt: skip


@pytest.mark.parametrize("bound", [True, False], ids=["publication", "standalone"])
@pytest.mark.parametrize("mode", MODES)
def test_a_changed_precondition_is_a_conflict_not_a_strategy_refusal(
    world: World, evidence: Callable[..., None], mode: str, bound: bool
) -> None:
    version = world.original()
    dispatch = world.apply(mode, version, binding() if bound else None)
    world.target.write_bytes(b"a later writer\n")
    before = identity(world.target)
    with recorded(world.root, "f", fail_link=errno.EPERM) as calls:
        outcome = dispatch()
    wanted = "version_conflict" if mode == "direct" else "external_change_detected"
    assert outcome["reason"] == wanted and calls.mutations == []
    _untouched(world, before)
    evidence(world, "natural", mode=mode, bound=bound, outcome=wanted, ops=calls.sequence)


@pytest.mark.parametrize("linkable", [True, False], ids=["link-works", "link-refused"])
@pytest.mark.parametrize("mode", MODES)
def test_a_same_byte_substitute_is_preserved_and_never_credited(
    world: World,
    evidence: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    linkable: bool,
) -> None:
    """Another writer's equal bytes, bound between the re-check and the link."""
    version = world.original()
    substitute: dict[str, Any] = {}

    def swap(_stage: str) -> None:
        other = world.root / "other"
        other.write_bytes(ORIGINAL)
        # A coarse clock could give both files one `mtime`, and so one identity.
        os.utime(other, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
        other.rename(world.target)
        substitute.update(identity(world.target))

    monkeypatch.setattr(world.store, "_after_recheck", swap)
    dispatch = world.apply(mode, version, binding())
    with recorded(world.root, "f", fail_link=None if linkable else errno.EPERM) as calls:
        outcome = dispatch()
    assert outcome["reason"] == "external_change_detected"
    after = identity(world.target)
    # A successful link of the substitute is taken back, which moves its ctime only.
    assert {**after, "ctime_ns": 0} == {**substitute, "ctime_ns": 0}
    assert world.preserved == [] and world.rows.versions == {}
    # `other -> f` in `swap` is a path rename outside the recorder's descriptors.
    assert calls.mutations == []
    evidence(world, "natural" if linkable else "injected", mode=mode, outcome=outcome["reason"],
             before=substitute, after=after, ops=calls.sequence)  # fmt: skip


# ---- the admitted path, creates and retries ------------------------------------------------


@pytest.mark.parametrize("mode", MODES)
def test_a_supported_replacement_links_then_renames_and_is_recorded_once(
    world: World, evidence: Callable[..., None], mode: str
) -> None:
    version = world.original()
    before = identity(world.target)
    dispatch = world.apply(mode, version, binding())
    with recorded(world.root, "f") as calls, Watcher(world.target) as watcher:
        outcome = dispatch()
    assert outcome["status"] == "applied"
    steps = [step for step in calls.sequence if step != "open-for-write"]
    linked, installed = steps.index("link<original"), steps.index("rename>original")
    assert linked < installed and DISPLACED not in steps
    assert "fsync" in steps[linked:installed] and "fsync" in steps[installed:]
    assert watcher.absent == 0
    (kept,) = world.preserved
    preimage = identity(world.root / ".my-pa" / "versions" / kept)
    assert (preimage["ino"], preimage["sha256"]) == (before["ino"], before["sha256"])
    assert world.target.read_bytes() == REPLACEMENT
    assert [row.version for row in world.rows.versions.values()] == [version]
    evidence(world, "natural", mode=mode, outcome="applied", before=before,
             after=identity(world.target), ops=calls.sequence,
             samples=watcher.samples, absent_samples=watcher.absent)  # fmt: skip


@pytest.mark.parametrize("bound", [True, False], ids=["publication", "standalone"])
@pytest.mark.parametrize("mode", MODES)
def test_a_create_publishes_once_and_refuses_an_existing_name(
    world: World, evidence: Callable[..., None], mode: str, bound: bool
) -> None:
    create = binding("create_exclusive_v1") if bound else None
    assert world.apply(mode, None, create)()["status"] == "applied"
    before = identity(world.target)
    with recorded(world.root, "f") as calls:
        assert world.apply(mode, None, create)()["reason"] == "exists"
    assert calls.mutations == []
    assert identity(world.target) == before and world.rows.versions == {}
    evidence(world, "natural", mode=mode, bound=bound, outcome="exists", ops=calls.sequence)


def test_a_direct_retry_is_refused_again_and_never_falls_back(
    world: World, evidence: Callable[..., None]
) -> None:
    version = world.original()
    before = identity(world.target)
    upload_id: str | None = None
    for attempt in ("attempt-1", "attempt-2", "attempt-3"):
        with recorded(world.root, "f", fail_link=errno.EPERM) as calls:
            outcome = world.direct(version, binding(attempt=attempt), upload_id=upload_id)
        upload_id = outcome["upload_id"]
        assert outcome["reason"] == REFUSED and calls.mutations == []
        _untouched(world, before)
    # The private stage outlives each refusal; its release belongs to the ledger (WP2).
    assert world.staged() == [upload_id]
    evidence(world, "injected", errno="EPERM", mode="direct", outcome=REFUSED, attempts=3)


def test_siblings_keep_their_own_outcomes_and_the_aggregate_is_partial(
    world: World, evidence: Callable[..., None]
) -> None:
    """Real effects on disk; the aggregate is the contract's function, not a ledger."""
    version = world.original()
    before = identity(world.target)
    world.store.mkdir("made")
    with recorded(world.root, "f", fail_link=errno.EPERM):
        refused = world.direct(version, binding())
        sibling = world.direct(None, binding("create_exclusive_v1"), path="made/sibling")
    waiting = world.pend(None, binding("create_exclusive_v1"), path="made/later")
    assert (refused["reason"], sibling["status"]) == (REFUSED, "applied")
    _untouched(world, before)
    items: list[tuple[str, str | None]] = [
        ("refused", REFUSED), ("verified", None), ("pending_approval", None),
    ]  # fmt: skip
    during = settle(items, ["created"])
    assert (during.state, during.terminal) == ("AWAITING_APPROVAL", False)
    assert world.approve(waiting)["status"] == "applied"
    assert settle([*items[:2], ("verified", None)], ["created"]).state == "PARTIAL"
    assert settle(items[:1], ["created"]).state == "PARTIAL"
    assert settle(items[:1], ["reused"]).state == "FAILED"
    evidence(world, "injected", errno="EPERM", outcome="PARTIAL", items=3)


# ---- process death -------------------------------------------------------------------------


def _die(world: World, change_id: str, point: str) -> int:
    command = [sys.executable, "-m", "tests.security.files_publication_guard_harness"]
    paths = [str(world.root.parent), str(world.state.parent), change_id, point]
    environment = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
    return subprocess.run(  # noqa: S603 - this test's own module and paths
        [*command, *paths], env=environment, check=False, timeout=60
    ).returncode


@pytest.mark.parametrize(
    ("point", "status"),
    [
        ("at-link-refusal", "applying"),
        ("before-refusal-persisted", "applying"),
        ("after-refusal-persisted", "failed"),
    ],
)
def test_a_killed_approval_leaves_the_original_bound_through_two_restarts(
    world: World, evidence: Callable[..., None], point: str, status: str
) -> None:
    """A real process death against the real pending-change files.

    Before the refusal is durable the change stays `applying`: no code
    reconciles it, so the oracle beyond "untouched, never re-applied" is WP2/WP5.
    """
    version = world.original()
    before = identity(world.target)
    change_id = world.pend(version, binding())
    assert _die(world, change_id, point) == 9
    _untouched(world, before)
    for _restart in range(2):
        again = World(world.root.parent, world.state.parent)
        change = again.pending.get(change_id)
        assert change is not None and change.status.value == status
        assert change.reason == (REFUSED if status == "failed" else None)
        with recorded(again.root, "f") as calls, pytest.raises(ApprovalRefused) as caught:
            again.approve(change_id)  # the link would now succeed
        assert caught.value.reason == "not_pending" and calls.mutations == []
        _untouched(again, before)
    evidence(world, "injected+killed", errno="EPERM", mode="approval", point=point,
             durable_status=status, before=before, after=identity(world.target),
             staged_left=len(world.staged("state")),
             apply_stage_left=len(world.staged()))  # fmt: skip


def test_a_killed_standalone_fallback_loses_the_name(
    world: World, evidence: Callable[..., None]
) -> None:
    """R04's hazard, reproduced: death after the displacing rename leaves the path absent."""
    version = world.original()
    before = identity(world.target)
    change_id = world.pend(version, None, absent=True)
    assert _die(world, change_id, "after-displacement") == 9
    assert identity(world.target) == {"bound": False}
    (kept,) = world.preserved
    assert identity(world.root / ".my-pa" / "versions" / kept)["ino"] == before["ino"]
    evidence(world, "injected+killed", errno="EPERM", mode="approval", point="after-displacement",
             before=before, after=identity(world.target), note="standalone")  # fmt: skip


# ---- what this candidate does not do ----------------------------------------------------------


def test_gap_a_substitute_after_the_install_is_still_reported_as_ours(
    world: World, evidence: Callable[..., None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """R03 requires the held descriptor's identity; the store still answers by name (WP4)."""
    version = world.original()
    observed = world.store._observed

    def swapped(directory: int, path: Any) -> Any:  # noqa: ANN401
        other = world.root / "other"
        other.write_bytes(REPLACEMENT)
        other.rename(world.target)
        return observed(directory, path)

    monkeypatch.setattr(world.store, "_observed", swapped)
    outcome = world.direct(version, binding())
    monkeypatch.undo()
    assert outcome["version"] == world.store.stat("f").version  # the other writer's file
    evidence(world, "natural", mode="direct", outcome="GAP: substitute credited")


def _intruder(world: World, moment: str) -> Callable[[str], None]:
    """Bind a competing file at the name once, at `moment` after the preimage link."""
    seen: list[str] = []

    def act(event: str) -> None:
        if moment in seen or (event != "link" and "link" not in seen):
            return
        seen.append(event)
        if event == moment:
            other = world.root / "other"
            other.write_bytes(b"a competing writer\n")
            other.rename(world.target)

    return act


def test_a_writer_just_after_the_link_is_detected_and_preserved(
    world: World, evidence: Callable[..., None]
) -> None:
    """The preimage's link count betrays it before the install."""
    version = world.original()
    with recorded(world.root, "f", after=_intruder(world, "link")) as calls:
        outcome = world.direct(version, binding())
    assert outcome["reason"] == "external_change_detected" and calls.mutations == []
    assert world.target.read_bytes() == b"a competing writer\n"
    assert world.preserved == [] and world.rows.versions == {}
    evidence(world, "natural", mode="direct", outcome=outcome["reason"], ops=calls.sequence)


def test_gap_a_writer_just_before_the_install_is_overwritten(
    world: World, evidence: Callable[..., None]
) -> None:
    """The store's documented window (no exchange-rename); the guard does not narrow it."""
    version = world.original()
    with recorded(world.root, "f", after=_intruder(world, "fsync")) as calls:
        outcome = world.direct(version, binding())
    assert outcome["status"] == "applied" and world.target.read_bytes() == REPLACEMENT
    assert DISPLACED not in calls.sequence
    evidence(world, "natural", mode="direct", outcome="GAP: competing bytes overwritten",
             ops=calls.sequence)  # fmt: skip


def test_gap_a_record_written_without_a_binding_is_a_standalone_write(
    world: World, evidence: Callable[..., None]
) -> None:
    """The guard needs the marker to be written; the ledger must own that (WP2, WP5)."""
    version = world.original()
    change_id = world.pend(version, None, absent=True)
    with recorded(world.root, "f", fail_link=errno.EPERM) as calls:
        assert world.approve(change_id)["status"] == "applied"
    assert DISPLACED in calls.sequence
    evidence(world, "injected", errno="EPERM", mode="approval", outcome="GAP: unmarked record")


def test_the_binding_round_trips_through_a_pending_record(world: World) -> None:
    world.original()
    change = world.pending.get(world.pend(None, binding(), path="n"))
    assert change is not None
    assert PublicationBinding.from_arguments(change.arguments["publication"]) == binding()

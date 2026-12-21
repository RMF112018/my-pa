"""A publication-bound write never displaces, overwrites or miscredits (BWFP R03, R04, F05).

Real store, real pending-change store, real approval operator; two dispatch
adapters stand in for the absent publication dispatcher (see the harness). Run
over disposable mounts with `BWFP_LINK_VOLUMES` and `BWFP_NOLINK_VOLUMES`.
"""

from __future__ import annotations

import errno
import json
import os
import random
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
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
from my_pa.domain.files.publication import PublicationBinding, UncertainInstall, settle
from my_pa.infrastructure.file_workspace import store as store_module
from my_pa.infrastructure.file_workspace.pending import _decode

REFUSED = "UNSUPPORTED_REPLACEMENT_STRATEGY"
DISPLACED = "rename<original"
MODES = ("direct", "approval")
UNVERIFIED = UncertainInstall.UNVERIFIED
INTRUSION = b"a competing writer\n"
#: Written, and digested, by the pending store of `5ca3547e` itself.
LEGACY_RECORD = (
    b'{"arguments":{"expected_version":"fv1_00000000000000000000000000000000000000000000000000'
    b'00000000000000","path":"f"},"client_ref":"local_principal:synthetic","created_at":"2026-'
    b'11-13T12:00:00+00:00","decided_at":null,"expires_at":"2026-11-13T12:15:00+00:00","operat'
    b'ion":"files.upload.finalize","owner_principal_id":"prn_fileswp5unit0001","pending_change'
    b'_id":"fwpnd_00000000000000000000000000000001","reason":null,"result":null,"sha256":"c661'
    b'92d8a5a7b680e02399b90c15e16ae3f609a4e2d8b84f4a2ecdafe18b45e6","size":22,"staged_upload_i'
    b'd":"fwupl_00000000000000000000000000000001","status":"pending","workspace_id":"work"}'
)
LEGACY_DIGEST = "b0c3cae7cb6beaac16ac9b25c8aaddc218dbcbf073934452c6b06cb80f4c88ec"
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
def swapping(world: World) -> World:
    """A volume that exchanges names; the others have their own refusal tests."""
    if not world.exchanges:
        pytest.skip("this volume cannot exchange names: publications are refused on it")
    return world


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
                "slots": len(world.slots),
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
    if not world.exchanges:
        world.assume_exchange()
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
    if not world.exchanges:
        world.assume_exchange()
    before = identity(world.target)
    dispatch = world.apply(mode, version, binding())
    with recorded(world.root, "f") as calls:
        outcome = dispatch()
    assert outcome["reason"] == REFUSED
    assert "link<original:EPERM" in calls.sequence and calls.mutations == []
    _untouched(world, before)
    evidence(world, "natural", errno="EPERM", mode=mode, outcome=outcome["reason"],
             before=before, after=identity(world.target), ops=calls.sequence)  # fmt: skip


@pytest.mark.parametrize("preflight", ["real", "assumed"])
@pytest.mark.parametrize("mode", MODES)
def test_a_volume_without_hard_links_refuses_naturally(
    linkless: World, evidence: Callable[..., None], mode: str, preflight: str
) -> None:
    """The private slot link refuses first; the original is not named at all."""
    version = linkless.original()
    assert linkless.preflight() == "ENOTSUP"  # a begin preflight would have refused already
    if preflight == "assumed":
        linkless.assume_exchange()
    before = identity(linkless.target)
    dispatch = linkless.apply(mode, version, binding())
    with recorded(linkless.root, "f") as calls, Watcher(linkless.target) as watcher:
        outcome = dispatch()
    assert outcome["reason"] == REFUSED
    assert "link:ENOTSUP" in calls.sequence and calls.mutations == []
    assert not any(event["original_is_source"] for event in calls.events)
    assert watcher.absent == 0
    _untouched(linkless, before)
    evidence(linkless, "natural", errno="ENOTSUP", mode=mode, outcome=outcome["reason"],
             before=before, after=identity(linkless.target), ops=calls.sequence,
             samples=watcher.samples, absent_samples=watcher.absent)  # fmt: skip


@pytest.mark.parametrize("mode", MODES)
def test_a_volume_without_hard_links_serves_standalone_but_no_publication_create(
    linkless: World, evidence: Callable[..., None], mode: str
) -> None:
    """Neither an exclusive link nor an exclusive rename: a racing create could be lost."""
    version = linkless.original()
    with recorded(linkless.root, "f") as calls:
        outcome = linkless.apply(mode, version, None)()
    assert outcome["status"] == "applied" and DISPLACED in calls.sequence
    created = linkless.apply(mode, None, binding("create_exclusive_v1"), path="new")()
    assert created["reason"] == REFUSED and not (linkless.root / "new").exists()
    assert linkless.apply(mode, None, None, path="new")()["status"] == "applied"
    evidence(linkless, "natural", errno="ENOTSUP", mode=mode, outcome=REFUSED,
             ops=calls.sequence, note="standalone displaced and created")  # fmt: skip


@pytest.mark.parametrize("mode", MODES)
def test_a_volume_without_an_exchange_refuses_before_naming_the_original(
    world: World, evidence: Callable[..., None], mode: str
) -> None:
    """Natural `ENOTSUP` from the store's own preflight on two private files."""
    if world.exchanges:
        pytest.skip("this volume exchanges names")
    version = world.original()
    before = identity(world.target)
    dispatch = world.apply(mode, version, binding())
    with recorded(world.root, "f") as calls:
        assert dispatch()["reason"] == REFUSED
    assert "exchange:ENOTSUP" in calls.sequence and calls.mutations == []
    assert not any(event["original_is_source"] for event in calls.events)
    _untouched(world, before)
    assert world.slots == []
    evidence(world, "natural", errno="ENOTSUP", mode=mode, outcome=REFUSED,
             before=before, after=identity(world.target), ops=calls.sequence)  # fmt: skip


@pytest.mark.parametrize(
    ("code", "reason"),
    [(errno.ENOTSUP, REFUSED), (errno.EINVAL, REFUSED), (errno.EIO, "unavailable")],
    ids=["ENOTSUP", "EINVAL", "EIO"],
)
@pytest.mark.parametrize("mode", MODES)
def test_an_exchange_refused_after_its_preflight_leaves_the_original_bound(
    world: World, evidence: Callable[..., None], mode: str, code: int, reason: str
) -> None:
    version = world.original()
    if not world.exchanges:
        world.assume_exchange()
    before = identity(world.target)
    dispatch = world.apply(mode, version, binding())
    with recorded(world.root, "f", fail_exchange=code) as calls:
        assert dispatch()["reason"] == reason
    assert calls.mutations == [] and world.preserved == [] and world.slots == []
    # The preimage link was made and taken back, which moves `ctime` and nothing else.
    assert {**identity(world.target), "ctime_ns": 0} == {**before, "ctime_ns": 0}
    assert world.rows.versions == {}
    evidence(world, "injected", errno=errno.errorcode[code], mode=mode, outcome=reason,
             before=before, after=identity(world.target), ops=calls.sequence)  # fmt: skip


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
    if not world.exchanges:
        world.assume_exchange()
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
    if not world.exchanges:
        world.assume_exchange()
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
def test_a_supported_replacement_links_then_exchanges_and_is_recorded_once(
    swapping: World, evidence: Callable[..., None], mode: str
) -> None:
    world = swapping
    version = world.original()
    before = identity(world.target)
    dispatch = world.apply(mode, version, binding())
    with recorded(world.root, "f") as calls, Watcher(world.target) as watcher:
        outcome = dispatch()
    assert outcome["status"] == "applied"
    steps = [step for step in calls.sequence if step != "open-for-write"]
    linked, installed = steps.index("link<original"), steps.index("exchange>original")
    assert linked < installed and DISPLACED not in steps
    assert "fsync" in steps[linked:installed] and "fsync" in steps[installed:]
    assert watcher.absent == 0
    (kept,) = world.preserved
    preimage = identity(world.root / ".my-pa" / "versions" / kept)
    assert (preimage["ino"], preimage["sha256"]) == (before["ino"], before["sha256"])
    assert world.target.read_bytes() == REPLACEMENT
    # The unchanged-target control: the credited version is the file's own.
    credited = outcome["version"] if mode == "direct" else outcome["result"]["entry"]["version"]
    assert credited == world.store.stat("f").version
    assert len(calls.mutations) == 1 and world.slots == [] and world.staged() == []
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
    if not world.exchanges:
        world.assume_exchange()
    before = identity(world.target)
    upload_id: str | None = None
    for attempt in ("attempt-1", "attempt-2", "attempt-3"):
        with recorded(world.root, "f", fail_link=errno.EPERM) as calls:
            outcome = world.direct(version, binding(attempt=attempt), upload_id=upload_id)
        upload_id = outcome["upload_id"]
        assert outcome["reason"] == REFUSED and calls.mutations == []
        _untouched(world, before)
    # The private stage outlives each refusal; its release belongs to the ledger (WP2).
    assert world.staged() == [f"{upload_id}.publication"]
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


# ---- G1: another writer between the preservation and the install -------------------------------


def _write_file(world: World, payload: bytes = INTRUSION, name: str = "f") -> dict[str, Any]:
    """Another writer replacing the name by its own rename, with its own `mtime`."""
    other = world.root / f"other-{random.random()}"  # noqa: S311
    other.write_bytes(payload)
    os.utime(other, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
    other.rename(world.root / name)
    return identity(world.root / name)


def _intrusion(world: World, kind: str) -> dict[str, Any]:
    if kind == "edit-in-place":
        with world.target.open("ab") as stream:
            stream.write(INTRUSION)
    elif kind == "delete":
        world.target.unlink()
    elif kind == "directory":
        world.target.unlink()
        world.target.mkdir()
        (world.target / "inside").write_bytes(INTRUSION)
        return {"ino": world.target.stat().st_ino}
    else:
        return _write_file(world, ORIGINAL if kind == "equal-bytes" else INTRUSION)
    return identity(world.target)


def _once(moment: str, act: Callable[[], None]) -> Callable[[str], None]:
    """Run `act` at the first `moment` after the preimage link."""
    seen: list[str] = []

    def hook(event: str) -> None:
        if moment in seen or (event != "link" and "link" not in seen):
            return
        seen.append(event)
        if event == moment:
            act()

    return hook


@pytest.mark.parametrize("kind", ["replace", "equal-bytes", "edit-in-place", "delete", "directory"])
@pytest.mark.parametrize("moment", ["link", "fsync", "exchange-next"])
@pytest.mark.parametrize("mode", MODES)
def test_g1_an_intervening_write_survives_at_its_name(
    swapping: World, evidence: Callable[..., None], mode: str, moment: str, kind: str
) -> None:
    """Same inode, bytes and `mtime`, at the name; nothing recorded or left behind."""
    world, theirs = swapping, {}
    version = world.original()
    dispatch = world.apply(mode, version, binding())
    hook = _once(moment, lambda: theirs.update(_intrusion(world, kind)))
    with recorded(world.root, "f", after=hook) as calls:
        outcome = dispatch()
    assert (outcome["status"], outcome["reason"]) == ("failed", "external_change_detected")
    if kind == "directory":
        assert world.target.stat().st_ino == theirs["ino"]
        assert (world.target / "inside").read_bytes() == INTRUSION
        after = {"ino": theirs["ino"]}
    else:
        after = identity(world.target)
        # Being exchanged out and back moves `ctime`; an in-place edit also keeps
        # the original's inode, whose preimage link is taken back.
        ignored = {"ctime_ns": 0, "nlink": 0}
        assert {**after, **ignored} == {**theirs, **ignored}
        assert after.get("nlink", 1) == 1
    assert world.preserved == [] and world.rows.versions == {} and world.slots == []
    assert DISPLACED not in calls.sequence
    # Caught before the install, or exchanged in and back out: never one way.
    assert len(calls.mutations) == (0 if moment == "link" or kind == "delete" else 2)
    evidence(world, "natural", mode=mode, moment=moment, kind=kind, outcome=outcome["reason"],
             before=theirs, after=after, mutations=len(calls.mutations),
             ops=calls.sequence)  # fmt: skip


@pytest.mark.parametrize("second", ["replace", "delete", "edit-ours"])
@pytest.mark.parametrize("mode", MODES)
def test_g1_a_second_writer_while_ours_is_visible_loses_nothing(
    swapping: World, evidence: Callable[..., None], mode: str, second: str
) -> None:
    """The latest writer keeps the name, the earlier object is kept, and nothing is claimed."""
    world, late = swapping, b"a second writer\n"
    version = world.original()
    dispatch = world.apply(mode, version, binding())
    first = _once("exchange-next", lambda: _intrusion(world, "replace") and None)
    fired: list[bool] = []

    def hook(event: str) -> None:
        first(event)
        if event == "exchanged" and not fired:
            fired.append(True)
            if second == "replace":
                _write_file(world, late)
            elif second == "delete":
                world.target.unlink()
            else:
                with world.target.open("ab") as stream:
                    stream.write(late)

    with recorded(world.root, "f", after=hook) as calls:
        outcome = dispatch()
    assert outcome["reason"] == "INDETERMINATE"
    assert outcome["status"] == ("uncertain" if mode == "direct" else "applying")
    (kept,) = world.slots
    if second == "replace":
        assert (world.target.read_bytes(), kept.read_bytes()) == (late, INTRUSION)
    elif second == "delete":
        assert not world.target.exists() and kept.read_bytes() == INTRUSION
    else:
        assert world.target.read_bytes() == INTRUSION
        assert kept.read_bytes() == REPLACEMENT + late
    assert world.rows.versions == {}
    evidence(world, "natural", mode=mode, kind=second, outcome="INDETERMINATE",
             mutations=len(calls.mutations), ops=calls.sequence)  # fmt: skip


@pytest.mark.parametrize("mode", MODES)
def test_g1_an_uncoordinated_writer_never_loses_its_file(
    swapping: World, evidence: Callable[..., None], mode: str
) -> None:
    """A free-running thread, no hooks: its one write always ends up at the name.

    It writes after the version was read. So either the publication finds it and
    puts it back, or installed first and was then replaced by it.
    """
    world = swapping
    outcomes: dict[str, int] = {}
    for seed in range(120):
        dispatch = world.apply(mode, world.original(), binding())
        theirs: dict[str, Any] = {}
        go = threading.Event()

        def write(
            go: threading.Event = go,
            theirs: dict[str, Any] = theirs,
            delay: float = random.Random(seed).uniform(0, 0.004),  # noqa: S311
        ) -> None:
            go.wait()
            time.sleep(delay)
            payload = b"writer %d\n" % time.time_ns()
            other = world.root / "racing"
            other.write_bytes(payload)
            theirs.update(ino=other.stat().st_ino, payload=payload)
            other.rename(world.target)

        writer = threading.Thread(target=write)
        writer.start()
        go.set()
        outcome = dispatch()
        writer.join()
        reason = str(outcome.get("reason") or outcome["status"])
        outcomes[reason] = outcomes.get(reason, 0) + 1
        if reason == "INDETERMINATE":
            held = [world.target, *world.slots]
            assert any(p.exists() and p.read_bytes() == theirs["payload"] for p in held)
        else:
            assert world.target.read_bytes() == theirs["payload"], outcome
            assert world.target.stat().st_ino == theirs["ino"]
        for slot in world.slots:
            slot.unlink()
    evidence(world, "natural", mode=mode, outcome=outcomes, rounds=120)


@pytest.mark.parametrize("raced", [False, True], ids=["alone", "raced"])
@pytest.mark.parametrize("mode", MODES)
def test_g1_an_error_from_an_exchange_that_happened_destroys_nothing(
    swapping: World, evidence: Callable[..., None], mode: str, raced: bool
) -> None:
    """An I/O error is not proof that the names stayed; whatever came out is kept."""
    world = swapping
    dispatch = world.apply(mode, world.original(), binding())
    hook = _once("exchange-next", lambda: _intrusion(world, "replace") and None)
    with recorded(world.root, "f", fail_after=errno.EIO, after=hook if raced else None) as calls:
        outcome = dispatch()
    assert outcome["reason"] == "INDETERMINATE"
    (kept,) = world.slots
    assert kept.read_bytes() == (INTRUSION if raced else ORIGINAL)
    (version,) = world.preserved
    assert (kept.parent / version).read_bytes() == ORIGINAL
    assert world.target.read_bytes() == REPLACEMENT and world.rows.versions == {}
    evidence(world, "injected", errno="EIO", mode=mode, raced=raced, outcome="INDETERMINATE",
             mutations=len(calls.mutations), ops=calls.sequence)  # fmt: skip


@pytest.mark.parametrize("mode", MODES)
def test_g2_an_error_from_a_create_that_happened_is_not_a_refusal(
    world: World, evidence: Callable[..., None], mode: str
) -> None:
    dispatch = world.apply(mode, None, binding("create_exclusive_v1"))
    with recorded(world.root, "f", fail_after=errno.EIO):
        outcome = dispatch()
    if mode == "direct":
        assert (outcome["status"], outcome["reason"]) == ("uncertain", UNVERIFIED)
    else:
        assert (outcome["status"], outcome["result"]["entry"]) == ("applied", None)
    assert world.target.read_bytes() == REPLACEMENT
    evidence(world, "injected", errno="EIO", mode=mode, outcome=UNVERIFIED)


@pytest.mark.parametrize("point", ["exchanged", "exchanged-with-intruder"])
def test_g1_death_between_the_exchange_and_its_check_destroys_nothing(
    swapping: World, evidence: Callable[..., None], point: str
) -> None:
    """The name is left holding ours: finding that and settling it needs the journal (WP4)."""
    world = swapping
    version = world.original()
    before = identity(world.target)
    change_id = world.pend(version, binding())
    assert _die(world, change_id, point) == 9
    (slot,) = world.slots
    assert slot.read_bytes() == (INTRUSION if "intruder" in point else ORIGINAL)
    (kept,) = world.preserved
    assert identity(world.root / ".my-pa" / "versions" / kept)["ino"] == before["ino"]
    assert world.target.read_bytes() == REPLACEMENT
    for _restart in range(2):
        again = World(world.root.parent, world.state.parent)
        change = again.pending.get(change_id)
        assert change is not None and (change.status.value, change.result) == ("applying", None)
        with recorded(again.root, "f") as calls, pytest.raises(ApprovalRefused) as caught:
            again.approve(change_id)
        assert caught.value.reason == "not_pending" and calls.mutations == []
        assert len(again.slots) == 1
    evidence(world, "natural+killed", mode="approval", point=point, durable_status="applying",
             outcome="kept, unsettled")  # fmt: skip


# ---- G2: what the attempt may say it installed --------------------------------------------------


def _substitute(world: World, kind: str, name: str) -> None:
    target = world.root / name
    if kind == "equal-bytes":
        _write_file(world, REPLACEMENT, name)
    elif kind == "other-bytes":
        _write_file(world, INTRUSION, name)
    elif kind == "edit-in-place":
        with target.open("ab") as stream:
            stream.write(INTRUSION)
    elif kind == "delete":
        target.unlink()
    else:  # the parent is replaced by one holding an equal file
        target.parent.rename(world.root / "moved-away")
        target.parent.mkdir()
        target.write_bytes(REPLACEMENT)


@pytest.mark.parametrize("moment", ["before-observation", "during-observation"])
@pytest.mark.parametrize(
    "kind", ["equal-bytes", "other-bytes", "edit-in-place", "delete", "parent-replaced"]
)
@pytest.mark.parametrize("intent", ["replace", "create"])
@pytest.mark.parametrize("mode", MODES)
def test_g2_a_substitute_never_supplies_the_version(
    swapping: World,
    evidence: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    intent: str,
    kind: str,
    moment: str,
) -> None:
    world, name = swapping, "d/f"
    world.store.mkdir("d")
    target, expected = world.root / name, None
    if intent == "replace":
        target.write_bytes(ORIGINAL)
        expected = world.store.stat(name).version
    strategy = "preserve_by_link_v1" if intent == "replace" else "create_exclusive_v1"
    dispatch = world.apply(mode, expected, binding(strategy), path=name)
    observe, digest = world.store._observed_install, store_module._hash_descriptor
    if moment == "before-observation":

        def swapped(*arguments: Any) -> Any:  # noqa: ANN401
            _substitute(world, kind, name)
            return observe(*arguments)

        monkeypatch.setattr(world.store, "_observed_install", swapped)
    else:

        def observing(*arguments: Any) -> Any:  # noqa: ANN401
            def hashed(descriptor: int) -> Any:  # noqa: ANN401
                _substitute(world, kind, name)
                return digest(descriptor)

            monkeypatch.setattr(store_module, "_hash_descriptor", hashed)
            return observe(*arguments)

        monkeypatch.setattr(world.store, "_observed_install", observing)
    outcome = dispatch()
    monkeypatch.undo()
    if mode == "direct":
        assert (outcome["status"], outcome["reason"]) == ("uncertain", UNVERIFIED)
    else:
        assert (outcome["status"], outcome["result"]["observation"]) == ("applied", UNVERIFIED)
        assert outcome["result"]["entry"] is None
        again = World(world.root.parent, world.state.parent)
        durable = again.pending.get(outcome["pending_change_id"])
        assert durable is not None and durable.result is not None
        assert durable.result["entry"] is None  # and so after a restart
        with pytest.raises(ApprovalRefused):
            again.approve(outcome["pending_change_id"])
    assert "version" not in outcome
    if target.exists():
        assert world.store.stat(name).version not in json.dumps(outcome)
    # The original was preserved before all this, so its own history row is true.
    assert [row.version for row in world.rows.versions.values()] == ([expected] if expected else [])
    assert len(world.preserved) == len(world.rows.versions)
    evidence(world, "natural", mode=mode, kind=kind, moment=moment, intent=intent,
             outcome=UNVERIFIED)  # fmt: skip


@pytest.mark.parametrize("mode", MODES)
def test_g2_a_replacement_after_the_observation_leaves_it_standing(
    swapping: World,
    evidence: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """R03: an observation is an instant. The version given is ours, not the later file's."""
    world = swapping
    dispatch = world.apply(mode, world.original(), binding())
    observe, seen = world.store._observed_install, []

    def then_replaced(*arguments: Any) -> Any:  # noqa: ANN401
        entry = observe(*arguments)
        seen.append(world.store.stat("f").version)
        _write_file(world, REPLACEMENT)
        return entry

    monkeypatch.setattr(world.store, "_observed_install", then_replaced)
    outcome = dispatch()
    credited = outcome["version"] if mode == "direct" else outcome["result"]["entry"]["version"]
    assert [credited] == seen and credited != world.store.stat("f").version
    evidence(world, "natural", mode=mode, outcome="ours, observed before")


def test_g2_death_before_the_result_is_saved_credits_nothing(
    swapping: World, evidence: Callable[..., None]
) -> None:
    world = swapping
    change_id = world.pend(world.original(), binding())
    assert _die(world, change_id, "before-applied-persisted") == 9
    _write_file(world, REPLACEMENT)  # equal bytes, after the death
    for _restart in range(2):
        again = World(world.root.parent, world.state.parent)
        change = again.pending.get(change_id)
        assert change is not None and (change.status.value, change.result) == ("applying", None)
        with pytest.raises(ApprovalRefused):
            again.approve(change_id)
    evidence(world, "natural+killed", mode="approval", outcome="no result, unsettled")


# ---- G3: a publication that lost its binding -----------------------------------------------------


@pytest.mark.parametrize("linkable", [True, False], ids=["link-works", "link-refused"])
@pytest.mark.parametrize("mode", MODES)
def test_g3_a_publication_without_its_binding_is_refused_not_standalone(
    world: World, evidence: Callable[..., None], mode: str, linkable: bool
) -> None:
    """The staged object still says what it is; retried and restarted, it stays refused."""
    version = world.original()
    before = identity(world.target)
    upload_id = None
    for _attempt in range(3):
        restarted = World(world.root.parent, world.state.parent)
        with recorded(world.root, "f", fail_link=None if linkable else errno.EPERM) as calls:
            if mode == "direct":
                outcome = world.direct(version, None, origin=True, upload_id=upload_id)
                upload_id = outcome["upload_id"]
            else:
                change_id = world.pend(version, None, absent=True, origin=True)
                outcome = restarted.approve(change_id)
        assert (outcome["status"], outcome["reason"]) == ("failed", REFUSED)
        assert not any(
            event["original_is_source"] or event["original_is_destination"]
            for event in calls.events
        )
        _untouched(world, before)
    if mode == "approval":
        with pytest.raises(ApprovalRefused) as caught:
            world.approve(change_id)
        assert caught.value.reason == "not_pending"
    evidence(world, "record", mode=mode, outcome=REFUSED, ops=calls.sequence, attempts=3)


@pytest.mark.parametrize("mode", MODES)
def test_g3_a_standalone_upload_with_a_binding_is_refused(
    world: World, evidence: Callable[..., None], mode: str
) -> None:
    version = world.original()
    before = identity(world.target)
    with recorded(world.root, "f") as calls:
        if mode == "direct":
            outcome = world.direct(version, binding(), origin=False)
        else:
            outcome = world.approve(world.pend(version, binding(), origin=False))
    assert outcome["reason"] == REFUSED and calls.mutations == []
    _untouched(world, before)
    evidence(world, "record", mode=mode, outcome=REFUSED, ops=calls.sequence)


@pytest.mark.parametrize("damage", ["two-origins", "unknown-origin", "missing"])
@pytest.mark.parametrize("bound", [True, False], ids=["publication", "standalone"])
def test_g3_an_ambiguous_or_unknown_origin_is_refused(
    world: World, evidence: Callable[..., None], bound: bool, damage: str
) -> None:
    version = world.original()
    before = identity(world.target)
    change_id = world.pend(version, binding() if bound else None, absent=not bound)
    directory = world.state / ".my-pa" / "staging"
    (staged,) = (directory / name for name in world.staged("state"))
    plain = directory / staged.name.removesuffix(".publication")
    if damage == "two-origins":
        other = plain if bound else plain.with_name(plain.name + ".publication")
        other.write_bytes(REPLACEMENT)
    elif damage == "unknown-origin":
        staged.rename(plain.with_name(plain.name + ".elsewhere"))
    else:
        staged.unlink()
    with recorded(world.root, "f") as calls:
        outcome = world.approve(change_id)
    wanted = "unsupported_entry" if damage == "two-origins" else "not_found"
    assert (outcome["status"], outcome["reason"]) == ("failed", wanted)
    assert calls.mutations == []
    _untouched(world, before)
    evidence(world, "record", mode="approval", kind=damage, bound=bound, outcome=wanted)


@pytest.mark.parametrize("linkable", [True, False], ids=["link-works", "link-refused"])
def test_g3_a_record_from_before_publications_is_still_a_standalone_write(
    world: World, evidence: Callable[..., None], linkable: bool
) -> None:
    """The bytes the baseline wrote, with its digest: nothing in it names an origin."""
    version = world.original()
    upload_id = "fwupl_00000000000000000000000000000001"
    change_id = "fwpnd_00000000000000000000000000000001"
    staging, pending = (world.state / ".my-pa" / name for name in ("staging", "pending"))
    for directory in (staging, pending):
        directory.mkdir(parents=True)
    (staging / upload_id).write_bytes(REPLACEMENT)
    record = json.loads(LEGACY_RECORD)
    assert pending_binding(_decode(LEGACY_RECORD)) == LEGACY_DIGEST
    record["arguments"]["expected_version"] = version
    (pending / f"{change_id}.json").write_text(
        json.dumps(record, sort_keys=True, separators=(",", ":"))
    )
    with recorded(world.root, "f", fail_link=None if linkable else errno.EPERM) as calls:
        outcome = world.approve(change_id)
    assert outcome["status"] == "applied" and world.target.read_bytes() == REPLACEMENT
    assert (DISPLACED in calls.sequence) is not linkable  # its supported fallback, unchanged
    assert len(world.rows.versions) == 1
    evidence(world, "natural" if linkable else "injected", mode="approval", outcome="applied",
             ops=calls.sequence, note="standalone")  # fmt: skip


def test_the_binding_round_trips_through_a_pending_record(world: World) -> None:
    world.original()
    change = world.pending.get(world.pend(None, binding(), path="n"))
    assert change is not None
    assert PublicationBinding.from_arguments(change.arguments["publication"]) == binding()

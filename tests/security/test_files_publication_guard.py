"""A publication never touches a target it did not create, or miscredits (BWFP R03, R04, WP2 B).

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
from tests.security import files_publication_guard_harness as harness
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


def _names_the_target(calls: Any) -> list[dict[str, Any]]:  # noqa: ANN401
    return [e for e in calls.events if e["original_is_source"] or e["original_is_destination"]]


def _refuses(world: World, dispatch: Callable[[], dict[str, Any]]) -> Any:  # noqa: ANN401
    """Dispatch a replacement: refused, nothing named the target, object and token unmoved."""
    before, token = identity(world.target), world.store.stat("f").version
    with recorded(world.root, "f") as calls, Watcher(world.target) as watcher:
        outcome = dispatch()
    assert (outcome["status"], outcome["reason"]) == ("failed", REFUSED)
    assert "version" not in outcome and "result" not in outcome
    assert _names_the_target(calls) == [] and calls.mutations == []
    assert "exchange" not in calls.sequence and watcher.absent == 0
    _untouched(world, before)
    assert world.store.stat("f").version == token
    return calls


def test_the_recorder_sees_an_exchange_when_there_is_one(
    world: World, evidence: Callable[..., None]
) -> None:
    """The positive control, and why a swap back is no preservation: the token moves."""
    if not world.exchanges:
        pytest.skip("this volume cannot exchange names")
    token = world.original()
    (world.root / "other").write_bytes(REPLACEMENT)
    before, directory = identity(world.target), os.open(world.root, os.O_RDONLY)
    try:
        with recorded(world.root, "f") as calls:
            harness.swap(directory, "other", "f")
            harness.swap(directory, "other", "f")
    finally:
        os.close(directory)
    assert calls.sequence == ["exchange>original"] * 2 and len(calls.mutations) == 2
    after = identity(world.target)
    assert (after["ino"], after["sha256"]) == (before["ino"], before["sha256"])
    moved = world.store.stat("f").version != token
    if sys.platform == "darwin":
        assert moved
    evidence(world, "control", ops=calls.sequence, before=before, after=after, token_moved=moved)


def test_the_store_has_no_call_that_exchanges() -> None:
    """One flagged rename exists, its flag is a constant, and it never replaces a name."""
    source = Path(store_module.__file__).read_text(encoding="utf-8")
    code = source.split('"""', 2)[2]
    assert code.count("libc.renameatx_np") == code.count("libc.renameat2") == 1
    assert store_module._EXCLUSIVE in ({0x4} if sys.platform == "darwin" else {0x1})
    assert "_EXCHANGE" not in code and "0x2" not in code


@pytest.mark.parametrize(
    "condition", ["plain", "link-probe-passes", "swap-capable", "immutable", "newer-version"]
)
@pytest.mark.parametrize("mode", MODES)
def test_a_replacement_is_refused_before_any_call_that_names_the_target(
    world: World, evidence: Callable[..., None], mode: str, condition: str
) -> None:
    """Whatever the volume could do: no label, probe or swap qualifies it."""
    version = world.original()
    if condition == "link-probe-passes":
        assert world.preflight() is None
        assert world.store.publication_support().create_exclusive is True
    if condition == "swap-capable" and not world.exchanges:
        pytest.skip("this volume cannot exchange names")
    if condition == "immutable":
        if not hasattr(os, "chflags"):
            pytest.skip("no immutable flag to set")
        os.chflags(world.target, stat.UF_IMMUTABLE)
        version = world.store.stat("f").version
    dispatch = world.apply(mode, version, binding())
    if condition == "newer-version":
        world.target.write_bytes(b"a later writer\n")
    calls = _refuses(world, dispatch)
    assert world.store.publication_support().conditional_replace is False
    evidence(world, "natural", mode=mode, condition=condition, outcome=REFUSED, ops=calls.sequence)


@pytest.mark.parametrize("mode", MODES)
def test_a_volume_without_hard_links_refuses_a_replacement(
    linkless: World, evidence: Callable[..., None], mode: str
) -> None:
    version = linkless.original()
    assert linkless.preflight() == "ENOTSUP"
    assert linkless.store.publication_support().create_exclusive is False
    calls = _refuses(linkless, linkless.apply(mode, version, binding()))
    evidence(linkless, "natural", mode=mode, outcome=REFUSED, ops=calls.sequence)


@pytest.mark.parametrize("claim", ["qualified", "eligible", "force", "replacement_authority"])
def test_a_persisted_claim_of_qualification_changes_nothing(
    world: World, evidence: Callable[..., None], claim: str
) -> None:
    """A stale or forged flag in the reviewed, digest-bound record is not an authority."""
    version = world.original()
    change = world.pend(version, {**binding().as_arguments(), claim: True})
    _refuses(world, lambda: world.approve(change))
    evidence(world, "record", mode="approval", kind=claim, outcome=REFUSED)


@pytest.mark.parametrize("mode", MODES)
def test_a_refusal_survives_a_changed_write_authority_and_a_restart(
    world: World, evidence: Callable[..., None], mode: str
) -> None:
    """The directory loses, then regains, the write bit between request, retry and restart."""
    version = world.original()
    for change, bits in enumerate((0o755, 0o555, 0o755)):
        dispatch = world.apply(mode, version, binding(attempt=f"attempt-{change}"))
        world.root.chmod(bits)
        try:
            _refuses(world, dispatch)
        finally:
            world.root.chmod(0o755)
        again = World(world.root.parent, world.state.parent)
        assert again.target.read_bytes() == ORIGINAL
    evidence(world, "natural", mode=mode, outcome=REFUSED, attempts=3)


@pytest.mark.parametrize("mode", MODES)
def test_an_uncoordinated_writer_always_keeps_its_file_and_token(
    world: World, evidence: Callable[..., None], mode: str
) -> None:
    """A free-running thread, no hooks: its write is never displaced, not even briefly."""
    rounds = 40
    for seed in range(rounds):
        dispatch = world.apply(mode, world.original(), binding())
        theirs: dict[str, Any] = {}
        go = threading.Event()

        def write(
            go: threading.Event = go,
            theirs: dict[str, Any] = theirs,
            delay: float = random.Random(seed).uniform(0, 0.002),  # noqa: S311
        ) -> None:
            go.wait()
            time.sleep(delay)
            theirs.update(_write_file(world, b"writer %d\n" % time.time_ns()))

        writer = threading.Thread(target=write)
        writer.start()
        go.set()
        outcome = dispatch()
        writer.join()
        assert outcome["reason"] == REFUSED
        assert identity(world.target) == theirs  # `ctime` too: nothing touched it since
    assert world.preserved == [] and world.rows.versions == {}
    evidence(world, "natural", mode=mode, outcome=REFUSED, rounds=rounds)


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
    wanted = REFUSED if bound else reason  # a publication never reaches the link
    assert outcome["reason"] == wanted and calls.mutations == []
    _untouched(world, before)
    evidence(world, "injected", errno=errno.errorcode[code], mode=mode, bound=bound,
             outcome=wanted, ops=calls.sequence)  # fmt: skip


@pytest.mark.parametrize("bound", [True, False], ids=["publication", "standalone"])
@pytest.mark.parametrize("mode", MODES)
def test_a_changed_precondition_is_a_conflict_for_a_standalone_write_only(
    world: World, evidence: Callable[..., None], mode: str, bound: bool
) -> None:
    version = world.original()
    dispatch = world.apply(mode, version, binding() if bound else None)
    world.target.write_bytes(b"a later writer\n")
    before = identity(world.target)
    with recorded(world.root, "f", fail_link=errno.EPERM) as calls:
        outcome = dispatch()
    wanted = "version_conflict" if mode == "direct" else "external_change_detected"
    if bound:
        wanted = REFUSED  # begin's order too: the strategy is judged before the version
    assert outcome["reason"] == wanted and calls.mutations == []
    _untouched(world, before)
    evidence(world, "natural", mode=mode, bound=bound, outcome=wanted, ops=calls.sequence)


# ---- creates and retries ------------------------------------------------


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
            again.approve(change_id)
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


# ---- what the attempt may say it installed: helpers


def _write_file(world: World, payload: bytes = INTRUSION, name: str = "f") -> dict[str, Any]:
    """Another writer replacing the name by its own rename, with its own `mtime`."""
    other = world.root / f"other-{random.random()}"  # noqa: S311
    other.write_bytes(payload)
    os.utime(other, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
    other.rename(world.root / name)
    return identity(world.root / name)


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
@pytest.mark.parametrize("mode", MODES)
def test_g2_a_substitute_never_supplies_the_version(
    world: World,
    evidence: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    kind: str,
    moment: str,
) -> None:
    name = "d/f"
    world.store.mkdir("d")
    target = world.root / name
    dispatch = world.apply(mode, None, binding("create_exclusive_v1"), path=name)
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
    assert world.rows.versions == {} and world.preserved == []
    evidence(world, "natural", mode=mode, kind=kind, moment=moment,
             outcome=UNVERIFIED)  # fmt: skip


@pytest.mark.parametrize("mode", MODES)
def test_g2_a_replacement_after_the_observation_leaves_it_standing(
    world: World,
    evidence: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """R03: an observation is an instant. The version given is ours, not the later file's."""
    dispatch = world.apply(mode, None, binding("create_exclusive_v1"))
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
    world: World, evidence: Callable[..., None]
) -> None:
    change_id = world.pend(None, binding("create_exclusive_v1"))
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

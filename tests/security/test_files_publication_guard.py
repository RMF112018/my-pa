"""A publication never loses another writer's bytes, or miscredits (BWFP R03, R04, S04).

Owner decision 2026-12-22: a replacement exchanges the staged object into the
name and examines what came out. The observed file is kept as the preimage; a
writer outside the product that got in after the last re-check is never put
back and never lost: its object is kept as its own history version and the item
is a conflict (`EXTERNAL_CHANGE_DISPLACED`). Volumes without the exchange or
hard links refuse replacements before the target is named.

Real store, real pending-change store, real approval operator; two dispatch
adapters stand in for the absent publication dispatcher (see the harness). Run
over disposable mounts with `BWFP_LINK_VOLUMES` and `BWFP_NOLINK_VOLUMES`.
"""

from __future__ import annotations

import errno
import hashlib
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
from functools import partial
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
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.files.publication import PublicationBinding, UncertainInstall, settle
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.file_workspace import store as store_module
from my_pa.infrastructure.file_workspace.pending import _decode

ROOT = Path(__file__).resolve().parents[2]
REFUSED = "UNSUPPORTED_REPLACEMENT_STRATEGY"
DISPLACED_CODE = "EXTERNAL_CHANGE_DISPLACED"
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
    _ = world.exchanges  # asked before a test puts faults in the way
    yield world
    if world.target.exists() and hasattr(os, "chflags"):
        os.chflags(world.target, 0)
    if volume is not None:
        shutil.rmtree(base, ignore_errors=True)


@pytest.fixture(params=["as-it-is", "no-exchange"])
def rename_calls(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every replacement also where names cannot be exchanged, as on DSM's 4.4 kernel."""
    if request.param == "no-exchange":
        harness.without_exchange(monkeypatch)


@pytest.fixture(params=LINKING)
def world(request: pytest.FixtureRequest, tmp_path: Path, rename_calls: None) -> Iterator[World]:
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


def test_the_store_exchanges_only_to_probe_and_install_and_never_puts_back() -> None:
    """One flagged-rename call site; two exchanges (the probe, the install). Only what the
    two-rename install moved out goes back, and only into a free name."""
    source = Path(store_module.__file__).read_text(encoding="utf-8")
    code = source.split('"""', 2)[2]
    assert code.count("libc.renameatx_np") == code.count("libc.renameat2") == 1
    assert code.count("_rename_at(_EXCHANGE,") == 2
    back = code.split("def _put_back(")[1].split("    def ")[0]
    assert "_rename_at(_EXCLUSIVE, versions, out, parent, name)" in back
    assert "os.rename" not in back and code.count("self._put_back(") == 2
    flags = (0x4, 0x2) if sys.platform == "darwin" else (0x1, 0x2)
    assert flags == (store_module._EXCLUSIVE, store_module._EXCHANGE)


def _outcome(outcome: dict[str, Any]) -> tuple[str, str | None]:
    return outcome["status"], outcome.get("reason")


def _replaced(world: World, mode: str, dispatch: Callable[[], dict[str, Any]], token: str) -> Any:  # noqa: ANN401
    """Dispatch a replacement that must succeed: put in without overwriting, preimage kept."""
    before = identity(world.target)
    with recorded(world.root, "f") as calls, Watcher(world.target) as watcher:
        outcome = dispatch()
    assert _outcome(outcome) == ("applied", None), outcome
    assert world.target.read_bytes() == REPLACEMENT
    assert DISPLACED not in calls.sequence
    named = [e["call"] for e in _names_the_target(calls) if e["call"] != "link"]
    if world.exchanges:
        assert named == ["exchange"] and watcher.absent == 0
    else:  # out, then in; neither overwrites, and the name is absent in between
        assert named == ["rename-exclusive"] * 2
    (kept,) = world.preserved
    assert identity(world.root / ".my-pa" / "versions" / kept)["ino"] == before["ino"]
    assert (world.root / ".my-pa" / "versions" / kept).read_bytes() == ORIGINAL
    assert [row.version for row in world.rows.versions.values()] == [token]
    return calls


@pytest.mark.parametrize("condition", ["plain", "link-probe-passes", "immutable", "newer-version"])
@pytest.mark.parametrize("mode", MODES)
def test_a_replacement_exchanges_in_and_keeps_the_preimage(
    world: World, evidence: Callable[..., None], mode: str, condition: str
) -> None:
    """Where the volume can do it safely; elsewhere refused before the target is named."""
    version = world.original()
    support = world.store.publication_support()
    assert support.conditional_replace is world.replaces
    if condition == "link-probe-passes":
        assert world.preflight() is None
        assert support.create_exclusive is True
    if condition == "immutable":
        if not hasattr(os, "chflags"):
            pytest.skip("no immutable flag to set")
        os.chflags(world.target, stat.UF_IMMUTABLE)
        version = world.store.stat("f").version
    dispatch = world.apply(mode, version, binding())
    if condition == "newer-version":
        later = _write_file(world, b"a later writer\n")
        with recorded(world.root, "f") as calls:
            outcome = dispatch()
        assert outcome["status"] == "failed" and calls.mutations == []
        assert identity(world.target) == later and world.rows.versions == {}
        evidence(world, "natural", mode=mode, condition=condition, outcome=outcome["reason"])
        return
    if condition == "immutable" or not world.replaces:
        before = identity(world.target)
        with recorded(world.root, "f") as calls:
            outcome = dispatch()
        assert outcome["status"] == "failed" and calls.mutations == []
        _untouched(world, before)
        evidence(world, "natural", mode=mode, condition=condition, outcome=outcome["reason"])
        return
    calls = _replaced(world, mode, dispatch, version)
    evidence(world, "natural", mode=mode, condition=condition, outcome="applied",
             ops=calls.sequence)  # fmt: skip


@pytest.mark.parametrize("mode", MODES)
def test_a_volume_without_hard_links_refuses_a_replacement(
    linkless: World, evidence: Callable[..., None], mode: str
) -> None:
    version = linkless.original()
    assert linkless.preflight() == "ENOTSUP"
    support = linkless.store.publication_support()
    assert (support.create_exclusive, support.conditional_replace) == (False, False)
    calls = _refuses(linkless, linkless.apply(mode, version, binding()))
    evidence(linkless, "natural", mode=mode, outcome=REFUSED, ops=calls.sequence)


@pytest.mark.parametrize("claim", ["qualified", "eligible", "force", "replacement_authority"])
def test_a_persisted_claim_of_qualification_changes_nothing(
    world: World, evidence: Callable[..., None], claim: str
) -> None:
    """A stale or forged flag in the reviewed, digest-bound record is not an authority.

    The volume decides: the outcome is the one a clean record gets.
    """
    version = world.original()
    change = world.pend(version, {**binding().as_arguments(), claim: True})
    if world.replaces:
        _replaced(world, "approval", lambda: world.approve(change), version)
    else:
        _refuses(world, lambda: world.approve(change))
    evidence(world, "record", mode="approval", kind=claim, exchanges=world.exchanges)


@pytest.mark.parametrize("mode", MODES)
def test_a_lost_write_authority_fails_untouched_and_a_restored_one_succeeds(
    world: World, evidence: Callable[..., None], mode: str
) -> None:
    """The directory loses, then regains, the write bit between request, retry and restart."""
    if not world.replaces:
        pytest.skip("this volume cannot replace without overwriting")
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root ignores the write bit")
    for change, bits in enumerate((0o555, 0o755)):
        version = world.original()
        world.rows.versions.clear()
        for kept in world.preserved:
            (world.root / ".my-pa" / "versions" / kept).unlink()
        before = identity(world.target)
        bound = binding(attempt=f"attempt-{change}")
        if mode == "direct":  # staged before the bit is lost, as a real request is
            upload_id = world.stage(world.store, origin=True)
            dispatch = partial(world.direct, version, bound, upload_id=upload_id)
        else:
            dispatch = world.apply(mode, version, bound)
        world.root.chmod(bits)
        try:
            with recorded(world.root, "f") as calls:
                outcome = dispatch()
        finally:
            world.root.chmod(0o755)
        if bits == 0o555:
            # An error, not a refusal: the preimage link was made and taken back,
            # so only `ctime` may have moved. Same object, bytes and `mtime`.
            assert outcome["status"] == "failed" and calls.mutations == []
            after = identity(world.target)
            assert {**after, "ctime_ns": 0} == {**before, "ctime_ns": 0}
            assert world.preserved == [] and world.rows.versions == {}
        else:
            assert _outcome(outcome) == ("applied", None)
        again = World(world.root.parent, world.state.parent)
        assert again.target.read_bytes() == (ORIGINAL if bits == 0o555 else REPLACEMENT)
    evidence(world, "natural", mode=mode, outcome="refused then applied", attempts=2)


def _kept_bytes(world: World) -> list[bytes]:
    versions = world.root / ".my-pa" / "versions"
    return [(versions / name).read_bytes() for name in world.preserved]


@pytest.mark.parametrize("mode", MODES)
def test_an_uncoordinated_writer_never_loses_its_bytes(
    world: World, evidence: Callable[..., None], mode: str
) -> None:
    """A free-running thread, no hooks: its bytes end at the name or in history, never lost."""
    if not world.replaces:
        pytest.skip("this volume cannot replace without overwriting")
    rounds, outcomes = 40, []
    for seed in range(rounds):
        dispatch = world.apply(mode, world.original(), binding())
        payload = b"writer %d\n" % time.time_ns()
        go = threading.Event()

        def write(
            go: threading.Event = go,
            payload: bytes = payload,
            delay: float = random.Random(seed).uniform(0, 0.002),  # noqa: S311
        ) -> None:
            go.wait()
            time.sleep(delay)
            _write_file(world, payload)

        writer = threading.Thread(target=write)
        writer.start()
        go.set()
        outcome = dispatch()
        writer.join()
        outcomes.append(outcome.get("reason"))
        held = world.target.read_bytes()
        assert held == payload or payload in _kept_bytes(world)
        if outcome.get("reason") == DISPLACED_CODE:
            assert held == REPLACEMENT
        if _outcome(outcome) == ("applied", None):
            assert held in {REPLACEMENT, payload}
        assert len(world.preserved) == len(world.rows.versions)
    evidence(world, "natural", mode=mode, rounds=rounds,
             outcomes=sorted({str(o) for o in outcomes}))  # fmt: skip


def _in_the_window(world: World, kind: str) -> Callable[[str], None]:
    """Act after the preimage is linked and verified, just before the exchange.

    The store's `fsync(versions)` is its last call before the exchange.
    """
    armed, done = [False], [False]

    def act(event: str) -> None:
        if event == "link":
            armed[0] = True
        elif event == "fsync" and armed[0] and not done[0]:
            done[0] = True
            if kind in {"edit-in-place", "edit-then-rename-over"}:
                with world.target.open("ab") as stream:
                    stream.write(INTRUSION)
            if kind == "edit-in-place":
                pass
            elif kind == "link-then-rename-over":
                os.link(world.target, world.root / "another-name")
                _write_file(world, INTRUSION)
            elif kind == "linked-file":
                _write_file(world, INTRUSION)
                os.link(world.target, world.root / "another-name")
            elif kind == "directory":
                world.target.unlink()
                world.target.mkdir()
                (world.target / "inside").write_bytes(INTRUSION)
            elif kind == "symlink":
                world.target.unlink()
                world.target.symlink_to("elsewhere")
            else:
                _write_file(world, INTRUSION)

    return act


def _assert_rows_describe_the_kept_files(world: World, observed: str) -> None:
    """An unedited preimage keeps the token observed at the path; any other row is of
    the object as it is kept."""
    versions = world.root / ".my-pa" / "versions"
    for version_id, row in world.rows.versions.items():
        kept = versions / version_id
        assert row.size == kept.lstat().st_size
        unedited = kept.read_bytes() == ORIGINAL
        assert row.version == (observed if unedited else store_module._token(kept.lstat()))


def _slot(name: str) -> bool:
    return name.startswith(".install-") and ".probe" not in name


def _came_out(world: World, preimage: str) -> str:
    """The name under `versions` of what an install took out of the path."""
    return f".install-{preimage}{'' if world.exchanges else '.out'}"


@pytest.mark.parametrize("nth", range(4))
@pytest.mark.parametrize("kind", ["rename-over", "edit-in-place"])
@pytest.mark.parametrize("mode", MODES)
def test_a_failed_sync_after_a_displacement_still_reports_it(
    world: World, evidence: Callable[..., None], mode: str, kind: str, nth: int
) -> None:
    """Each sync after the exchange fails in turn: the kept object keeps its id and row."""
    if not world.replaces:
        pytest.skip("this volume cannot replace without overwriting")
    version = world.original()
    dispatch = world.apply(mode, version, binding())
    intrude = _in_the_window(world, kind)
    exchanged, seen, failed = [False], [0], [False]

    def act(event: str) -> None:
        intrude(event)
        if event == "exchange":
            exchanged[0] = True
        elif event == "fsync" and exchanged[0]:
            seen[0] += 1
            if seen[0] == nth + 1:
                failed[0] = True
                raise OSError(errno.EIO, os.strerror(errno.EIO))

    with recorded(world.root, "f", after=act):
        outcome = dispatch()
    assert failed[0]
    assert outcome["reason"] == DISPLACED_CODE
    result = outcome["result"]
    kept = {result["preimage_version_id"], result["displaced_version_id"]}
    assert set(world.rows.versions) == kept == set(world.preserved)
    assert result["cleanup_complete"] is False
    assert any(INTRUSION in payload for payload in _kept_bytes(world))
    _assert_rows_describe_the_kept_files(world, version)
    assert world.target.read_bytes() == REPLACEMENT
    assert result["installed_version"] == world.store.stat("f").version
    evidence(world, "injected", errno="EIO", mode=mode, kind=kind, sync=nth,
             outcome=DISPLACED_CODE)  # fmt: skip


@pytest.mark.parametrize("kind", ["rename-over", "edit-in-place"])
@pytest.mark.parametrize("name", ["slot", "staged"])
@pytest.mark.parametrize("mode", MODES)
def test_a_failed_unlink_after_a_displacement_still_reports_it(
    world: World, evidence: Callable[..., None], mode: str, name: str, kind: str
) -> None:
    if not world.replaces:
        pytest.skip("this volume cannot replace without overwriting")
    if (name, kind) == ("slot", "rename-over"):
        pytest.skip("the slot is renamed, not unlinked")
    version = world.original()
    dispatch = world.apply(mode, version, binding())
    refused: list[str] = []

    def fail(unlinked: str) -> bool:
        hit = _slot(unlinked) if name == "slot" else unlinked.startswith("fwupl_")
        refused.extend([unlinked] * hit)
        return hit

    with recorded(world.root, "f", fail_unlink=fail, after=_in_the_window(world, kind)):
        outcome = dispatch()
    assert refused and outcome["reason"] == DISPLACED_CODE
    result = outcome["result"]
    assert result["cleanup_complete"] is False
    # A preimage still sharing its object with the slot is said to be unreadable.
    assert result["displaced_readable"] is result["preimage_readable"] is (name == "staged")
    displaced = result["displaced_version_id"]
    if name == "staged":
        world.store.open_preserved_version(displaced).close()
    else:
        with pytest.raises(FilesRefusal):
            world.store.open_preserved_version(displaced)
    assert set(world.rows.versions) == {result["preimage_version_id"], displaced}
    _assert_rows_describe_the_kept_files(world, version)
    evidence(world, "injected", errno="EIO", mode=mode, kind=kind, unlink=name,
             outcome=DISPLACED_CODE)  # fmt: skip


@pytest.mark.parametrize("mode", MODES)
def test_a_failed_slot_unlink_after_a_clean_exchange_is_unverified(
    world: World, evidence: Callable[..., None], mode: str
) -> None:
    """Nothing was displaced, but the preimage still has two names: no version is given."""
    if not world.replaces:
        pytest.skip("this volume cannot replace without overwriting")
    dispatch = world.apply(mode, world.original(), binding())
    with recorded(world.root, "f", fail_unlink=_slot):
        outcome = dispatch()
    if mode == "direct":
        assert (outcome["status"], outcome["reason"]) == ("uncertain", UNVERIFIED)
    else:
        assert (outcome["status"], outcome["result"]["entry"]) == ("applied", None)
    assert outcome["result"]["preimage_readable"] is False
    with pytest.raises(FilesRefusal):
        world.store.open_preserved_version(outcome["result"]["preimage_version_id"])
    assert set(world.rows.versions) == set(world.preserved)
    assert world.target.read_bytes() == REPLACEMENT
    evidence(world, "injected", errno="EIO", mode=mode, outcome=UNVERIFIED)


def _break_after_the_exchange(
    world: World, monkeypatch: pytest.MonkeyPatch, fault: str
) -> list[bool]:
    """One call after the exchange fails, or the exchange works and reports an error."""
    exchanged, hit, preimage = [False], [False], [""]
    flagged, lstat = store_module._rename_at, world.store._lstat

    def failed() -> OSError:
        hit[0] = True
        return OSError(errno.EIO, os.strerror(errno.EIO))

    def rename(flag: int, source: int, name: str, target: int, target_name: str) -> None:
        if fault == "displaced-rename" and exchanged[0]:
            raise failed()
        if fault == "no-exchange+slot-lstat" and target_name == "f":
            exchanged[0], preimage[0] = True, name.removeprefix(".install-")
            raise failed()
        if fault == "slot-gone" and target_name == "f" and not name.endswith(".out"):
            os.unlink(name, dir_fd=source)
            raise failed()
        flagged(flag, source, name, target, target_name)
        if target_name == "f" and not name.endswith(".out"):
            exchanged[0], preimage[0] = True, name.removeprefix(".install-")
            if fault.startswith("exchange-reports-error"):
                raise failed()
            if fault == "exchange-interrupted":
                hit[0] = True
                raise RuntimeError("synthetic interruption")

    def status(directory: int, name: str) -> os.stat_result | None:
        if exchanged[0] and (
            (fault.endswith("slot-lstat") and _slot(name))
            or (fault == "displaced-lstat" and name.startswith("fwver_") and name != preimage[0])
            or (fault == "preimage-lstat" and name == preimage[0])
        ):
            raise failed()
        return lstat(directory, name)

    monkeypatch.setattr(store_module, "_rename_at", rename)
    monkeypatch.setattr(world.store, "_lstat", status)
    return hit


@pytest.mark.parametrize(
    "fault",
    [
        "slot-lstat",
        "displaced-rename",
        "displaced-lstat",
        "exchange-reports-error+slot-lstat",
        "exchange-interrupted",
    ],
)
@pytest.mark.parametrize("mode", MODES)
def test_an_unproven_replacement_says_where_the_displaced_object_is(
    world: World,
    evidence: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    fault: str,
) -> None:
    if not world.replaces:
        pytest.skip("this volume cannot replace without overwriting")
    version = world.original()
    dispatch = world.apply(mode, version, binding())
    hit = _break_after_the_exchange(world, monkeypatch, fault)
    with recorded(world.root, "f", after=_in_the_window(world, "rename-over")):
        outcome = dispatch()
    assert hit[0] and outcome["reason"] == "INDETERMINATE"
    assert outcome["status"] == ("uncertain" if mode == "direct" else "applying")
    result = outcome["result"]
    preimage = result["preimage_version_id"]
    versions = world.root / ".my-pa" / "versions"
    held = [versions / name for name in result["kept_names"] if (versions / name).exists()]
    assert [path.read_bytes() for path in held] == [INTRUSION]
    assert (versions / preimage).read_bytes() == ORIGINAL
    assert set(world.rows.versions) == {preimage}
    assert world.rows.versions[preimage].version == version
    assert result["preimage_readable"] is True
    assert world.target.read_bytes() == REPLACEMENT
    if mode == "approval":
        # Still `applying`, and yet an outcome: listed, shown and in the journal.
        (listed,) = world.operator.list_pending("work")
        shown = world.operator.show("work", listed["pending_change_id"])
        assert shown["result"] == listed["result"] == result
        assert _journal(world)[-1]["reason"] == "INDETERMINATE"
        assert world.staged("state")  # undecided, so the reviewed content is kept
    evidence(world, "injected", errno="EIO", mode=mode, fault=fault, outcome="INDETERMINATE")


def _journal(world: World) -> list[dict[str, Any]]:
    lines = (world.state / ".my-pa" / "decisions.jsonl").read_text().splitlines()
    return [json.loads(line) for line in lines]


def _slots(world: World) -> list[str]:
    versions = world.root / ".my-pa" / "versions"
    return [p.name for p in versions.iterdir() if p.name.startswith(".install-")]


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("recheck+slot-lstat", "unavailable"),
        ("other-writer+slot-lstat", "external_change_detected"),
        ("every-lstat", "unavailable"),
        ("probe-not-put-back", "unavailable"),
        ("exchange-fails+later-slot-lstat", "unavailable"),
        ("slot-link-reports-error", "unavailable"),
        ("preimage-link-reports-error", "unavailable"),
    ],
)
@pytest.mark.parametrize("mode", MODES)
def test_a_failure_with_no_exchange_is_an_ordinary_refusal(
    world: World,
    evidence: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    fault: str,
    reason: str,
) -> None:
    """Never attempted, or shown not to have happened: nothing is in doubt, so there is
    no uncertain outcome, no row, and no name left behind."""
    if not world.exchanges:
        pytest.skip("its faults are in the exchange; see the recovery tests for two renames")
    dispatch = world.apply(mode, world.original(), binding())
    armed, hits = [False], list[str]()
    can_exchange, after_recheck = world.store._can_exchange, world.store._after_recheck
    lstat, rename, link = world.store._lstat, os.rename, os.link
    flagged, refused = store_module._rename_at, [False]

    def failed(name: str) -> OSError:
        hits.append(name)
        return OSError(errno.EIO, os.strerror(errno.EIO))

    def probed(versions: int, slot: str) -> bool:
        answer = can_exchange(versions, slot)
        armed[0] = fault == "recheck+slot-lstat"
        return answer

    def rechecked(operation: str) -> None:
        after_recheck(operation)
        if fault == "other-writer+slot-lstat":
            _write_file(world, INTRUSION)
        armed[0] = fault in {"other-writer+slot-lstat", "every-lstat"}

    def exchanged(flag: int, source: int, name: str, target: int, target_name: str) -> None:
        if fault == "exchange-fails+later-slot-lstat" and target_name == "f":
            refused[0] = True
            raise failed(name)
        flagged(flag, source, name, target, target_name)

    def status(directory: int, name: str) -> os.stat_result | None:
        private = _slot(name) or (fault == "every-lstat" and name.startswith("fwver_"))
        if armed[0] and (private or (fault == "recheck+slot-lstat" and name == "f")):
            raise failed(name)
        # The first look after the failed exchange answers; any later one does not.
        armed[0] = armed[0] or (refused[0] and _slot(name))
        return lstat(directory, name)

    def renamed(source: Any, target: Any, **where: Any) -> None:  # noqa: ANN401
        if fault == "probe-not-put-back" and str(source).endswith(".probe"):
            raise failed(str(source))
        rename(source, target, **where)

    def linked(source: Any, target: Any, **where: Any) -> None:  # noqa: ANN401
        link(source, target, **where)
        named = "slot" if _slot(str(target)) else "preimage" if source == "f" else ""
        if fault == f"{named}-link-reports-error":
            raise failed(str(target))

    monkeypatch.setattr(os, "link", linked)
    monkeypatch.setattr(world.store, "_can_exchange", probed)
    monkeypatch.setattr(world.store, "_after_recheck", rechecked)
    monkeypatch.setattr(world.store, "_lstat", status)
    monkeypatch.setattr(os, "rename", renamed)
    monkeypatch.setattr(store_module, "_rename_at", exchanged)
    outcome = dispatch()
    assert (outcome["status"], outcome["reason"]) == ("failed", reason)
    assert outcome.get("result") is None
    # The other writer is the failure there; its slot is taken back unexamined.
    assert hits or fault == "other-writer+slot-lstat"
    armed[0] = False
    assert world.rows.versions == {} and world.preserved == [] and _slots(world) == []
    expected = INTRUSION if fault == "other-writer+slot-lstat" else ORIGINAL
    assert world.target.read_bytes() == expected and identity(world.target)["nlink"] == 1
    evidence(world, "injected", errno="EIO", mode=mode, fault=fault, outcome=reason)


@pytest.mark.parametrize("mode", MODES)
def test_a_slot_holding_another_object_is_refused_and_never_unlinked(
    world: World, evidence: Callable[..., None], monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    if not world.replaces:
        pytest.skip("this volume cannot replace without overwriting")
    dispatch = world.apply(mode, world.original(), binding())
    versions = world.root / ".my-pa" / "versions"

    def replaced(_operation: str) -> None:
        (slot,) = _slots(world)
        (versions / "foreign").write_bytes(INTRUSION)
        (versions / "foreign").replace(versions / slot)

    monkeypatch.setattr(world.store, "_after_recheck", replaced)
    outcome = dispatch()
    assert (outcome["status"], outcome["reason"]) == ("failed", "external_change_detected")
    (slot,) = _slots(world)
    assert (versions / slot).read_bytes() == INTRUSION
    assert world.preserved == [] and world.rows.versions == {}
    assert world.target.read_bytes() == ORIGINAL and identity(world.target)["nlink"] == 1
    evidence(world, "injected", mode=mode, fault="slot-replaced", outcome=outcome["reason"])


def _runbook_blocks() -> list[str]:
    """The shell blocks of the recovery steps, as an operator would paste them."""
    text = (ROOT / "ops" / "runbooks" / "files-workspace.md").read_text(encoding="utf-8")
    steps = text.split("**The recovery steps.**")[1].split("### 9.5")[0]
    blocks = [part.split("```")[0] for part in steps.split("```sh\n")[1:]]
    assert len(blocks) == 7
    return blocks


#: The blocks, in order; the fourth is pasted only when there is no room for a copy.
LOOK, BACK, COPY, NO_ROOM, STAGING, SLOT, _PROBE = range(7)
USUAL = (LOOK, BACK, COPY, STAGING, SLOT, _PROBE)


def _recover(
    world: World,
    preimage: str,
    *,
    path: str = "f",
    blocks: tuple[int, ...] = USUAL,
    cwd: Path | None = None,
) -> str:
    """Run the runbook's own blocks in order, with only its placeholders filled in."""
    written = _runbook_blocks()
    script = "".join(written[each] for each in blocks)
    for placeholder, value in {
        "<work root>": str(world.root),
        "<path of the change>": path,
        "<version id>": preimage,
        "<sha256 of the change>": hashlib.sha256(REPLACEMENT).hexdigest(),
    }.items():
        assert script.count(placeholder) == 1
        script = script.replace(placeholder, value)
    return subprocess.run(
        ["/bin/sh"],
        input=script,
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
        cwd=cwd or world.root,
    ).stdout


def _assert_recovered(world: World, preimage: str, live: bytes, history: bytes) -> None:
    """Each object has one name, history is safe from the live file, and both are usable."""
    kept = world.root / ".my-pa" / "versions" / preimage
    assert (world.target.read_bytes(), kept.read_bytes()) == (live, history)
    assert identity(world.target)["nlink"] == identity(kept)["nlink"] == 1
    assert _slots(world) == [] and world.preserved == [preimage]
    with world.target.open("ab") as stream:
        stream.write(INTRUSION)
    assert kept.read_bytes() == history
    world.store.open_preserved_version(preimage).close()
    applied = world.direct(world.store.stat("f").version, binding(attempt="attempt-2"))
    assert applied["status"] == "applied"


@pytest.mark.parametrize("mode", MODES)
def test_the_runbook_recovers_an_indeterminate_change_that_replaced_nothing(
    world: World, evidence: Callable[..., None], monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """The live file and its preimage are one object, which the product refuses."""
    if not world.exchanges:
        pytest.skip("without an exchange the old file goes back and its names are removed")
    dispatch = world.apply(mode, world.original(), binding())
    with monkeypatch.context() as patched:
        hit = _break_after_the_exchange(world, patched, "no-exchange+slot-lstat")
        outcome = dispatch()
    assert hit[0] and outcome["reason"] == "INDETERMINATE"
    preimage = outcome["result"]["preimage_version_id"]
    assert outcome["result"]["preimage_readable"] is False
    refused = world.direct(world.store.stat("f").version, binding())
    assert refused["reason"] == "unsupported_entry"
    _recover(world, preimage)
    _assert_recovered(world, preimage, ORIGINAL, ORIGINAL)
    evidence(world, "injected", errno="EIO", mode=mode, fault="no-exchange+slot-lstat")


@pytest.mark.parametrize("point", ["after-preimage-link", "after-exchange"])
def test_the_runbook_recovers_a_change_whose_process_died(
    world: World, evidence: Callable[..., None], point: str
) -> None:
    """A real death: no reason, no result, no row, and a live file with a second name."""
    if not world.replaces:
        pytest.skip("this volume cannot replace without overwriting")
    change_id = world.pend(world.original(), binding())
    assert _die(world, change_id, point) == 9
    again = World(world.root.parent, world.state.parent)
    shown = again.operator.show("work", change_id)
    assert shown["status"] == "applying" and not {"reason", "result"} & set(shown)
    refused = again.direct(again.store.stat("f").version, binding())
    assert refused["reason"] == "unsupported_entry"
    (slot,) = _slots(again)
    preimage = slot.removeprefix(".install-").removesuffix(".out")
    _recover(again, preimage)
    live = REPLACEMENT if point == "after-exchange" else ORIGINAL
    _assert_recovered(again, preimage, live, ORIGINAL)
    evidence(world, "injected+killed", mode="approval", point=point)


@pytest.mark.parametrize("mode", MODES)
def test_the_runbook_recovers_a_refusal_that_could_not_clean_up(
    world: World, evidence: Callable[..., None], monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    if not world.replaces:
        pytest.skip("this volume cannot replace without overwriting")
    dispatch = world.apply(mode, world.original(), binding())
    flagged = store_module._rename_at

    def refused(flag: int, source: int, name: str, target: int, target_name: str) -> None:
        if target_name == "f" and not name.endswith(".out"):
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        flagged(flag, source, name, target, target_name)

    def private(name: str) -> bool:
        return _slot(name) or name.startswith("fwver_")

    with monkeypatch.context() as patched:
        patched.setattr(store_module, "_rename_at", refused)
        with recorded(world.root, "f", fail_unlink=private):
            outcome = dispatch()
    assert (outcome["status"], outcome["reason"]) == ("failed", "unavailable")
    (preimage,) = world.preserved
    assert identity(world.target)["nlink"] == 2 and _slots(world) == [f".install-{preimage}"]
    _recover(world, preimage)
    _assert_recovered(world, preimage, ORIGINAL, ORIGINAL)
    evidence(world, "injected", errno="EIO", mode=mode, fault="cleanup-unlinks")


@pytest.mark.parametrize("state", ["other-writer-in-slot", "no-preimage", "no-live-file"])
def test_the_runbook_removes_nothing_that_may_be_an_only_copy(world: World, state: str) -> None:
    world.original()
    versions = world.root / ".my-pa" / "versions"
    versions.mkdir(parents=True, exist_ok=True)
    (world.root / ".my-pa" / "staging").mkdir(exist_ok=True)
    preimage = issue_identifier(IdKind.FILE_VERSION)
    kept, slot = versions / preimage, versions / f".install-{preimage}"
    if state != "no-preimage":
        kept.write_bytes(b"synthetic edited preimage\n")
    slot.write_bytes(INTRUSION)
    if state == "no-live-file":
        world.target.unlink()
    held = {path: path.read_bytes() for path in (kept, slot, world.target) if path.exists()}
    _recover(world, preimage)
    assert {path: path.read_bytes() for path in held} == held
    assert not list(versions.glob("*.copy"))


@pytest.mark.parametrize("state", ["stopped", "installed", "taken", "not-stopped"])
def test_the_runbook_puts_back_only_a_file_that_a_stopped_change_moved_out(
    world: World, state: str
) -> None:
    """The state two renames can leave where names cannot be exchanged."""
    world.original()
    versions, staging, preimage = _areas(world)
    kept, slot = versions / preimage, versions / f".install-{preimage}"
    out = versions / f"{slot.name}.out"
    staged = staging / issue_identifier(IdKind.FILE_UPLOAD)
    staged.write_bytes(REPLACEMENT)
    os.link(world.target, kept)
    world.target.rename(out)
    if state in {"stopped", "taken"}:
        os.link(staged, slot)
    if state == "installed":
        os.link(staged, world.target)
    if state == "taken":
        world.target.write_bytes(INTRUSION)
    _recover(world, preimage)
    live = {"stopped": ORIGINAL, "installed": REPLACEMENT, "taken": INTRUSION}.get(state)
    assert (world.target.read_bytes() if world.target.exists() else None) == live
    assert kept.read_bytes() == ORIGINAL and kept.stat().st_nlink == 1
    assert live is None or world.target.stat().st_nlink == 1
    assert _slots(world) == []


def _areas(world: World) -> tuple[Path, Path, str]:
    """`versions/` and `staging/`, made if needed, and a new version id."""
    areas = [world.root / ".my-pa" / name for name in ("versions", "staging")]
    for area in areas:
        area.mkdir(parents=True, exist_ok=True)
    return areas[0], areas[1], issue_identifier(IdKind.FILE_VERSION)


def test_the_runbook_copies_history_and_leaves_the_live_file_its_own_object(world: World) -> None:
    world.original()
    versions, _, preimage = _areas(world)
    world.target.chmod(0o640)
    os.utime(world.target, ns=(10**18, 10**18))
    os.link(world.target, versions / preimage)
    live = identity(world.target)["ino"]
    _recover(world, preimage)
    kept = (versions / preimage).stat()
    assert identity(world.target)["ino"] == live != kept.st_ino
    assert (kept.st_mode & 0o777, kept.st_mtime_ns) == (0o640, 10**18)


def test_the_runbook_takes_only_the_live_files_name_out_of_staging(world: World) -> None:
    """Other uploads are waiting there, and other areas may hold the live file's object."""
    world.original()
    versions, staging, preimage = _areas(world)
    waiting = staging / issue_identifier(IdKind.FILE_UPLOAD)
    waiting.write_bytes(INTRUSION)
    os.link(world.target, staging / "was-the-upload")
    other = versions / issue_identifier(IdKind.FILE_VERSION)
    os.link(world.target, other)
    _recover(world, preimage)
    assert [each.name for each in staging.iterdir()] == [waiting.name]
    assert waiting.read_bytes() == INTRUSION
    assert other.samefile(world.target)


@pytest.mark.parametrize("state", ["one-object", "two-objects", "symlink-to-id", "id-is-symlink"])
def test_the_runbook_without_room_removes_only_a_second_name(world: World, state: str) -> None:
    world.original()
    versions, _, preimage = _areas(world)
    kept = versions / preimage
    if state == "one-object":
        os.link(world.target, kept)
    elif state == "id-is-symlink":
        kept.symlink_to(world.target)
    else:
        kept.write_bytes(INTRUSION)
    if state == "symlink-to-id":
        world.target.unlink()
        world.target.symlink_to(kept)
    (versions / f"{preimage}.copy").write_bytes(ORIGINAL[:3])  # what a full volume left
    _recover(world, preimage, blocks=(LOOK, NO_ROOM))
    assert not list(versions.glob("*.copy"))
    if state == "one-object":
        assert not kept.exists()
        assert identity(world.target)["nlink"] == 1
        assert world.target.read_bytes() == ORIGINAL
    else:
        assert kept.is_symlink() is (state == "id-is-symlink")
        assert kept.read_bytes() == (ORIGINAL if kept.is_symlink() else INTRUSION)
        assert world.target.exists()


@pytest.mark.parametrize("block", [COPY, STAGING])
def test_the_runbook_changes_nothing_through_a_symlink_at_the_live_path(
    world: World, block: int
) -> None:
    world.original()
    versions, staging, preimage = _areas(world)
    only = (versions if block == COPY else staging) / preimage
    only.write_bytes(INTRUSION)
    world.target.unlink()
    world.target.symlink_to(only)
    held = identity(only)["ino"]
    _recover(world, preimage)
    assert (identity(only)["ino"], only.read_bytes()) == (held, INTRUSION)
    assert world.target.is_symlink()


@pytest.mark.parametrize("kind", ["fifo", "link-to-id", "link-to-the-change", "id-links-to-slot"])
def test_the_runbook_keeps_a_slot_that_is_not_a_plain_second_name(world: World, kind: str) -> None:
    world.original()
    versions, _, preimage = _areas(world)
    kept, slot, elsewhere = versions / preimage, versions / f".install-{preimage}", world.root / "e"
    elsewhere.write_bytes(REPLACEMENT)
    if kind == "id-links-to-slot":
        slot.write_bytes(INTRUSION)
        kept.symlink_to(slot)
    else:
        kept.write_bytes(ORIGINAL)
        if kind == "fifo":
            os.mkfifo(slot)  # reading it would never end
        else:
            slot.symlink_to(kept if kind == "link-to-id" else elsewhere)
    held = slot.lstat()
    _recover(world, preimage)
    assert (slot.lstat().st_ino, slot.lstat().st_mode) == (held.st_ino, held.st_mode)
    assert elsewhere.read_bytes() == REPLACEMENT


def test_the_runbook_stops_when_there_is_no_versions_directory(
    world: World, tmp_path: Path
) -> None:
    """Without the stop, every later command would act in the directory it was pasted in."""
    world.original()
    preimage, here = issue_identifier(IdKind.FILE_VERSION), tmp_path / "somewhere" / "else"
    here.mkdir(parents=True)
    (here / preimage).write_bytes(ORIGINAL)
    os.link(here / preimage, here / f".install-{preimage}")
    _recover(world, preimage, cwd=here)
    assert {each.name for each in here.iterdir()} == {preimage, f".install-{preimage}"}


def test_the_runbook_accepts_any_character_in_a_path(world: World) -> None:
    world.original()
    (world.root / ".my-pa" / "versions").mkdir(parents=True, exist_ok=True)
    name = 'o\'brien "$HOME" `x` \\ file'
    (world.root / name).write_bytes(ORIGINAL)
    printed = _recover(world, "none", path=name, blocks=(LOOK,))
    assert str(identity(world.root / name)["ino"]) in printed


@pytest.mark.parametrize("name", ["slot", "preimage"])
@pytest.mark.parametrize("mode", MODES)
def test_a_private_name_someone_else_made_is_never_unlinked(
    world: World,
    evidence: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    name: str,
) -> None:
    """It appears after the store saw it absent, so only the link itself can tell."""
    if not world.replaces:
        pytest.skip("this volume cannot replace without overwriting")
    dispatch = world.apply(mode, world.original(), binding())
    versions, link = world.root / ".my-pa" / "versions", os.link
    made: list[Path] = []

    def raced(source: Any, target: Any, **where: Any) -> None:  # noqa: ANN401
        hit = _slot(str(target)) if name == "slot" else source == "f"
        if hit and not made:
            made.append(versions / str(target))
            made[0].write_bytes(INTRUSION)
        link(source, target, **where)

    monkeypatch.setattr(os, "link", raced)
    outcome = dispatch()
    reason = "unavailable" if name == "slot" else "exists"
    assert (outcome["status"], outcome["reason"]) == ("failed", reason)
    assert made[0].read_bytes() == INTRUSION
    assert world.target.read_bytes() == ORIGINAL and world.rows.versions == {}
    evidence(world, "injected", errno="EEXIST", mode=mode, name=name, outcome=reason)


@pytest.mark.parametrize("mode", MODES)
def test_a_slot_that_vanished_proves_nothing_and_costs_no_preimage(
    world: World, evidence: Callable[..., None], monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    if not world.replaces:
        pytest.skip("this volume cannot replace without overwriting")
    if not world.exchanges:
        pytest.skip("only an exchange leaves the slot in doubt; the old file goes back")
    dispatch = world.apply(mode, world.original(), binding())
    hit = _break_after_the_exchange(world, monkeypatch, "slot-gone")
    outcome = dispatch()
    assert hit[0] and outcome["reason"] == "INDETERMINATE"
    assert world.preserved == [outcome["result"]["preimage_version_id"]]
    assert set(world.rows.versions) == set(world.preserved)
    evidence(world, "injected", errno="EIO", mode=mode, fault="slot-gone")


@pytest.mark.parametrize("kind", [None, "edit-in-place"])
@pytest.mark.parametrize("mode", MODES)
def test_a_slot_unlink_that_fails_once_is_tried_again(
    world: World, evidence: Callable[..., None], mode: str, kind: str | None
) -> None:
    if not world.replaces:
        pytest.skip("this volume cannot replace without overwriting")
    version = world.original()
    dispatch = world.apply(mode, version, binding())
    refused: list[str] = []

    def once(name: str) -> bool:
        if not _slot(name) or refused:
            return False
        refused.append(name)
        return True

    act = None if kind is None else _in_the_window(world, kind)
    with recorded(world.root, "f", fail_unlink=once, after=act):
        outcome = dispatch()
    assert refused and _slots(world) == []
    if kind is None:
        assert _outcome(outcome) == ("applied", None)
        assert "observation" not in (outcome.get("result") or {})
    else:
        result = outcome["result"]
        assert outcome["reason"] == DISPLACED_CODE
        assert result["cleanup_complete"] is result["preimage_readable"] is True
    (preimage,) = world.rows.versions
    world.store.open_preserved_version(preimage).close()
    _assert_rows_describe_the_kept_files(world, version)
    evidence(world, "injected", errno="EIO", mode=mode, kind=kind)


@pytest.mark.parametrize("fault", ["slot-lstat", "preimage-lstat"])
@pytest.mark.parametrize("mode", MODES)
def test_an_edited_preimage_is_described_as_kept_or_said_to_be_unexamined(
    world: World,
    evidence: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    fault: str,
) -> None:
    if not world.replaces:
        pytest.skip("this volume cannot replace without overwriting")
    version = world.original()
    dispatch = world.apply(mode, version, binding())
    hit = _break_after_the_exchange(world, monkeypatch, fault)
    with recorded(world.root, "f", after=_in_the_window(world, "edit-in-place")):
        outcome = dispatch()
    assert hit[0] and outcome["reason"] == "INDETERMINATE"
    result = outcome["result"]
    preimage = result["preimage_version_id"]
    slot = _came_out(world, preimage)
    # With the slot unexamined, the preimage still shares its object with it.
    assert result["preimage_readable"] is False
    assert result["kept_names"] == ([slot] if fault == "slot-lstat" else [preimage, slot])
    assert _kept_bytes(world) == [ORIGINAL + INTRUSION]
    assert set(world.rows.versions) == {preimage}
    if fault == "slot-lstat":
        _assert_rows_describe_the_kept_files(world, version)
    else:
        assert world.rows.versions[preimage].version == version
    evidence(world, "injected", errno="EIO", mode=mode, fault=fault, outcome="INDETERMINATE")


@pytest.mark.parametrize("cause", ["another-name", "unexamined"])
@pytest.mark.parametrize("mode", MODES)
def test_a_displacement_says_when_its_preimage_cannot_be_read(
    world: World,
    evidence: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    cause: str,
) -> None:
    """Another name needs no fault; an unexamined preimage is never called complete."""
    if not world.replaces:
        pytest.skip("this volume cannot replace without overwriting")
    version = world.original()
    dispatch = world.apply(mode, version, binding())
    kind = "link-then-rename-over"
    if cause == "unexamined":
        kind = "edit-then-rename-over"
        _break_after_the_exchange(world, monkeypatch, "preimage-lstat")
    with recorded(world.root, "f", after=_in_the_window(world, kind)):
        outcome = dispatch()
    assert outcome["reason"] == DISPLACED_CODE
    result = outcome["result"]
    assert (result["preimage_readable"], result["displaced_readable"]) == (False, True)
    assert result["cleanup_complete"] is (cause == "another-name")
    assert set(world.rows.versions) == {
        result["preimage_version_id"],
        result["displaced_version_id"],
    }
    if cause == "another-name":
        _assert_rows_describe_the_kept_files(world, version)
        with pytest.raises(FilesRefusal):
            world.store.open_preserved_version(result["preimage_version_id"])
    evidence(world, "injected", mode=mode, kind=cause, outcome=DISPLACED_CODE)


@pytest.mark.parametrize("intruder", [None, "rename-over"])
@pytest.mark.parametrize("mode", MODES)
def test_an_exchange_that_worked_but_reported_an_error_is_examined(
    world: World,
    evidence: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    intruder: str | None,
) -> None:
    if not world.replaces:
        pytest.skip("this volume cannot replace without overwriting")
    dispatch = world.apply(mode, world.original(), binding())
    hit = _break_after_the_exchange(world, monkeypatch, "exchange-reports-error")
    act = None if intruder is None else _in_the_window(world, intruder)
    with recorded(world.root, "f", after=act):
        outcome = dispatch()
    assert hit[0] and world.target.read_bytes() == REPLACEMENT
    if intruder is None:
        assert _outcome(outcome) == ("applied", None)
    else:
        assert outcome["reason"] == DISPLACED_CODE and INTRUSION in _kept_bytes(world)
    assert set(world.rows.versions) == set(world.preserved)
    evidence(world, "injected", errno="EIO", mode=mode, intruder=intruder)


@pytest.mark.parametrize("mode", MODES)
def test_a_displaced_file_with_another_name_is_kept_but_is_never_a_version(
    world: World, evidence: Callable[..., None], mode: str
) -> None:
    """Its bytes can still change through the other name, and are never read out."""
    if not world.replaces:
        pytest.skip("this volume cannot replace without overwriting")
    dispatch = world.apply(mode, world.original(), binding())
    with recorded(world.root, "f", after=_in_the_window(world, "linked-file")):
        outcome = dispatch()
    assert outcome["reason"] == DISPLACED_CODE
    result = outcome["result"]
    assert (result["displaced_kind"], result["displaced_readable"]) == ("file", False)
    assert set(world.rows.versions) == {result["preimage_version_id"]}
    assert INTRUSION in _kept_bytes(world)
    evidence(world, "injected", mode=mode, kind="linked-file", outcome=DISPLACED_CODE)


@pytest.mark.parametrize("kind", ["directory", "symlink"])
@pytest.mark.parametrize("mode", MODES)
def test_a_displaced_non_file_is_kept_and_named_but_is_never_a_version(
    world: World, evidence: Callable[..., None], mode: str, kind: str
) -> None:
    if not world.replaces:
        pytest.skip("this volume cannot replace without overwriting")
    dispatch = world.apply(mode, world.original(), binding())
    with recorded(world.root, "f", after=_in_the_window(world, kind)):
        outcome = dispatch()
    assert outcome["reason"] == DISPLACED_CODE
    result = outcome["result"]
    preimage, displaced = result["preimage_version_id"], result["displaced_version_id"]
    kept = world.root / ".my-pa" / "versions" / displaced
    if kind == "directory":
        assert result["displaced_kind"] == "directory"
        assert (kept / "inside").read_bytes() == INTRUSION
    else:
        assert result["displaced_kind"] == "other"
        assert kept.readlink() == Path("elsewhere")
    assert set(world.rows.versions) == {preimage}
    assert sorted(world.preserved) == sorted([preimage, displaced])
    assert world.target.read_bytes() == REPLACEMENT
    evidence(world, "injected", mode=mode, kind=kind, outcome=DISPLACED_CODE)


@pytest.mark.parametrize("kind", ["rename-over", "edit-in-place", "edit-then-rename-over"])
@pytest.mark.parametrize("mode", MODES)
def test_a_writer_inside_the_window_is_displaced_kept_and_never_put_back(
    world: World, evidence: Callable[..., None], mode: str, kind: str
) -> None:
    """The interval POSIX cannot close: what it can no longer do is lose bytes."""
    if not world.replaces:
        pytest.skip("this volume cannot replace without overwriting")
    version = world.original()
    original_ino = identity(world.target)["ino"]
    dispatch = world.apply(mode, version, binding())
    with (
        recorded(world.root, "f", after=_in_the_window(world, kind)) as calls,
        Watcher(world.target) as watcher,
    ):
        outcome = dispatch()
    assert outcome["reason"] == DISPLACED_CODE
    assert outcome["status"] == ("conflict" if mode == "direct" else "failed")
    result = outcome["result"]
    assert world.target.read_bytes() == REPLACEMENT
    named = [e["call"] for e in _names_the_target(calls) if e["call"] != "link"]
    if world.exchanges:
        assert named.count("exchange") == 1 and watcher.absent == 0  # never exchanged back
    else:
        assert named.count("rename-exclusive") == 2  # out and in, and never back
    versions = world.root / ".my-pa" / "versions"
    preimage, displaced = result["preimage_version_id"], result["displaced_version_id"]
    if kind == "edit-in-place":
        assert preimage == displaced and world.preserved == [preimage]
        assert (versions / preimage).read_bytes() == ORIGINAL + INTRUSION
        assert identity(versions / preimage)["ino"] == original_ino
    else:
        assert sorted(world.preserved) == sorted([preimage, displaced])
        edited = INTRUSION if kind == "edit-then-rename-over" else b""
        assert (versions / preimage).read_bytes() == ORIGINAL + edited
        assert (versions / displaced).read_bytes() == INTRUSION
        assert identity(versions / displaced)["nlink"] == 1
    assert set(world.rows.versions) == {preimage, displaced}
    assert (result["displaced_kind"], result["displaced_readable"]) == ("file", True)
    assert result["cleanup_complete"] is result["preimage_readable"] is True
    if mode == "approval":  # decided, so no longer listed: its ids are still shown
        assert world.operator.list_pending("work") == []
        assert world.operator.show("work", outcome["pending_change_id"])["result"] == result
    _assert_rows_describe_the_kept_files(world, version)
    assert result["installed_version"] == world.store.stat("f").version
    assert not [p for p in versions.iterdir() if p.name.startswith(".install-")]
    evidence(world, "injected", mode=mode, kind=kind, outcome=DISPLACED_CODE,
             ops=calls.sequence)  # fmt: skip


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
    # The preimage link is the one that fails, for both; a publication on a volume
    # that cannot replace without overwriting is refused before any link.
    wanted = REFUSED if bound and not world.replaces else reason
    assert outcome["reason"] == wanted and calls.mutations == []
    _untouched(world, before)
    evidence(world, "injected", errno=errno.errorcode[code], mode=mode, bound=bound,
             outcome=wanted, ops=calls.sequence)  # fmt: skip


@pytest.mark.parametrize("bound", [True, False], ids=["publication", "standalone"])
@pytest.mark.parametrize("mode", MODES)
def test_a_changed_precondition_is_a_conflict_for_both(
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
    volume = "exchange" if world.exchanges else "no-exchange"
    paths = [str(world.root.parent), str(world.state.parent), change_id, point, volume]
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


def test_a_death_right_after_the_exchange_loses_nothing(
    world: World, evidence: Callable[..., None]
) -> None:
    """Killed between the exchange and its examination: the name holds the publication,
    the observed file is kept twice (preimage and slot), and the change stays unsettled."""
    if not world.replaces:
        pytest.skip("this volume cannot replace without overwriting")
    version = world.original()
    before = identity(world.target)
    change_id = world.pend(version, binding())
    assert _die(world, change_id, "after-exchange") == 9
    assert world.target.read_bytes() == REPLACEMENT
    versions = world.root / ".my-pa" / "versions"
    kept = [p for p in versions.iterdir() if not p.name.startswith("._")]
    assert {identity(p)["ino"] for p in kept} == {before["ino"]} and len(kept) == 2
    again = World(world.root.parent, world.state.parent)
    change = again.pending.get(change_id)
    assert change is not None and change.status.value == "applying"
    evidence(world, "injected+killed", mode="approval", point="after-exchange",
             kept=sorted(p.name for p in kept))  # fmt: skip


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
        assert change is not None and change.status.value == "applying"
        assert set(change.result or {}) == {"copy_version"}  # evidence for a recovery, and
        assert again.operator.show("work", change_id).get("result") is None  # shown to nobody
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

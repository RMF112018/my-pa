"""BWFP WP4: a publication install that dies at any step is settled from the names it left.

A forked child runs the real `publish_upload` and exits before its Nth change to
the filesystem, for every N until one call finishes. The parent then recovers.
Nothing here is simulated but the death.
"""

from __future__ import annotations

import errno
import hashlib
import os
import secrets
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from my_pa.contracts.ports import FileWorkspaceUnavailableError
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.files.publication import (
    ExternalChangeDisplaced,
    PublicationBinding,
    ReplacementStrategy,
    StrategyRefusal,
    UncertainInstall,
    attempt_preimage_id,
    displaced_version_id,
)
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.file_workspace import store as module
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore

OLD, NEW, FOREIGN = b"the old content", b"the new content, longer", b"another writer's"
SAME_LENGTH = b"their new words"
assert len(SAME_LENGTH) == len(OLD)
SHA = hashlib.sha256(NEW).hexdigest()
#: More steps than any install takes; every loop must end well before it.
STEPS = 40


class Case:
    """One target, one staged object, and what recovering the attempt concluded."""

    def __init__(self, root: Path, *, replaces: bool, foreign: bytes = FOREIGN) -> None:
        root.mkdir()
        self.foreign = foreign
        self.root, self.target = root, root / "f"
        self.store = FilesystemFileWorkspaceStore(root, disk_reserve_bytes=0)
        self.upload = issue_identifier(IdKind.FILE_UPLOAD)
        self.preimage = attempt_preimage_id(f"fwatt_{secrets.token_hex(16)}") if replaces else None
        self.expected = None
        if replaces:
            self.target.write_bytes(OLD)
            self.expected = self.store.stat("f").version
        self.store.begin_upload(self.upload, publication=True)
        self.store.append_upload(self.upload, 0, iter([NEW]), limit=len(NEW))

    def install(self) -> None:
        strategy = (
            ReplacementStrategy.CREATE_EXCLUSIVE
            if self.preimage is None
            else ReplacementStrategy.PRESERVE_BY_LINK
        )
        self.store.publish_upload(
            self.upload,
            "f",
            length=len(NEW),
            sha256=SHA,
            expected_version=self.expected,
            preimage_version_id=self.preimage,
            publication=PublicationBinding("p", "i", "a", strategy.value),
        )

    def dies_before(self, step: int, *, intrude: str | None = None) -> bool:
        """Run the install in a child that exits before change number `step`; whether it did."""
        return self._dies(self.install, step, intrude)

    def recovery_dies_before(self, step: int) -> bool:
        return self._dies(self.recover, step, None)

    def _dies(self, work: Callable[[], object], step: int, intrude: str | None) -> bool:
        child = os.fork()
        if child == 0:  # pragma: no cover - another process
            try:
                _arm(step, self.intrusion, intrude, self.preimage)
                work()
            except (ExternalChangeDisplaced, FilesRefusal):
                os._exit(0)  # an answer: the call ended
            except UncertainInstall as uncertain:
                # Someone took the name in the gap, so the old file could not go back.
                os._exit(0 if intrude == "gap" and uncertain.code.startswith("INDET") else 3)
            except BaseException:
                os._exit(3)
            os._exit(0)
        code = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
        assert code in (0, 9), code
        return code == 9

    def intrusion(self) -> None:
        """Someone else saves the file, the usual way: a new object renamed over it."""
        other = self.root / "theirs"
        other.write_bytes(self.foreign)
        other.replace(self.target)

    def recover(self) -> str:
        try:
            done = self.store.recover_upload(
                self.upload, "f", sha256=SHA, preimage_version_id=self.preimage
            )
        except ExternalChangeDisplaced as displaced:
            assert displaced.preimage_version_id == self.preimage
            assert self.kept(displaced.displaced_version_id) == self.foreign
            assert displaced.displaced_readable and displaced.preimage_readable
            return "displaced"
        except UncertainInstall as uncertain:
            return uncertain.code
        if done is None:
            return "nothing"
        assert done.entry.version == self.store.stat("f").version
        assert done.preimage_version_id == self.preimage
        assert (done.preimage_size == len(OLD)) is (self.preimage is not None)
        return "installed"

    def content(self) -> bytes:
        """What is at the path; in the one moment it may be absent, what was moved out of it."""
        if self.target.exists():
            return self.target.read_bytes()
        slot = f".install-{self.preimage}"
        assert not _exchanges()
        assert {slot, f"{slot}.out"} <= self.names("versions")
        return (self.root / ".my-pa" / "versions" / f"{slot}.out").read_bytes()

    def came_out(self) -> str:
        """The name under `versions` of what an install took out of the path."""
        return f".install-{self.preimage}{'' if _exchanges() else '.out'}"

    def names(self, area: str) -> set[str]:
        directory = self.root / ".my-pa" / area
        return {each.name for each in directory.iterdir()} if directory.exists() else set()

    def kept(self, version_id: str) -> bytes:
        path = self.root / ".my-pa" / "versions" / version_id
        assert path.stat().st_nlink == 1
        return path.read_bytes()


#: Whether this test's volume exchanges names, asked by the fixture `exchanges`.
_VOLUME = {"exchanges": True}


def _exchanges() -> bool:
    return _VOLUME["exchanges"]


def _arm(step: int, intrusion: Callable[[], None], when: str | None, preimage: str | None) -> None:
    """Exit before change number `step`; intrude after the preimage link, before the old file is
    taken out of its name, or in the gap before the new one gets it."""
    seen, intruded = 0, False

    def counted(call: Callable[..., Any]) -> Callable[..., Any]:
        def changes(*arguments: Any, **named: Any) -> Any:  # noqa: ANN401 - any os call
            nonlocal seen, intruded
            if seen == step:
                os._exit(9)
            seen += 1
            before = seen
            if call is rename and not intruded:
                intruded = (when == "exchanging" and "f" in arguments[1:]) or (
                    when == "gap" and arguments[-1] == "f"
                )
                if intruded:
                    intrusion()
                    seen = before
            answer = call(*arguments, **named)
            if when == "linked" and call is link and arguments[1] == preimage:
                intrusion()
                seen = before
            return answer

        return changes

    link, rename = os.link, module._rename_at
    for name in ("link", "unlink", "rename", "fchmod", "fsync"):
        setattr(os, name, counted(getattr(os, name)))
    module._rename_at = counted(module._rename_at)


@pytest.fixture(autouse=True, params=["as-it-is", "no-exchange"])
def exchanges(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Every case also as on DSM's 4.4 kernel: btrfs there answers `EINVAL` to an exchange."""
    real = module._rename_at

    def refused(flag: int, *names: Any) -> None:  # noqa: ANN401
        if flag == module._EXCHANGE:
            raise OSError(errno.EINVAL, os.strerror(errno.EINVAL))
        real(flag, *names)

    if request.param == "no-exchange":
        monkeypatch.setattr(module, "_rename_at", refused)
    names = [tmp_path / "one", tmp_path / "other"]
    for each in names:
        each.touch()
    directory = os.open(tmp_path, os.O_RDONLY)
    try:
        module._rename_at(module._EXCHANGE, directory, "one", directory, "other")
        _VOLUME["exchanges"] = True
    except OSError:
        _VOLUME["exchanges"] = False
    finally:
        os.close(directory)
        for each in names:
            each.unlink()


@pytest.fixture
def cases(tmp_path: Path) -> Iterator[Callable[..., Case]]:
    made = 0

    def case(*, replaces: bool, foreign: bytes = FOREIGN) -> Case:
        nonlocal made
        made += 1
        return Case(tmp_path / f"root-{made}", replaces=replaces, foreign=foreign)

    yield case


def test_a_replace_that_died_anywhere_is_settled_without_doubt(cases: Callable[..., Case]) -> None:
    """AC-06: nothing happened, or it is installed and the old file is history. Never a guess."""
    found: list[str] = []
    for step in range(STEPS):
        case = cases(replaces=True)
        assert case.preimage is not None
        died = case.dies_before(step)
        content = case.content()
        answer = case.recover()
        assert case.target.read_bytes() == content
        assert case.target.stat().st_nlink == 1
        if answer == "nothing":
            assert content == OLD
            assert case.names("versions") == set()
            assert case.names("staging") == {f"{case.upload}.publication"}
        else:
            assert content == NEW
            assert case.kept(case.preimage) == OLD
            assert case.names("versions") == {case.preimage}
            assert case.names("staging") == set()
        # Asked again (its settlement was lost), it changes nothing and claims no more.
        again = case.recover()
        assert (content, case.target.read_bytes()) == (content, content)
        assert again == ("nothing" if answer == "nothing" else UncertainInstall.UNVERIFIED)
        found.append(answer)
        if not died:
            break
    else:
        pytest.fail("the install never finished")
    # In this order: untouched, then observed, then gone from staging and only provable.
    assert found == sorted(found, key=["nothing", "installed", UncertainInstall.UNVERIFIED].index)
    assert {"nothing", "installed", UncertainInstall.UNVERIFIED} == set(found)


def test_a_replace_retried_after_nothing_happened_never_lands_on_new_bytes(
    cases: Callable[..., Case],
) -> None:
    """The retry carries the same precondition, so it installs over the old file or refuses."""
    for step in range(STEPS):
        case = cases(replaces=True)
        case.dies_before(step)
        if case.recover() != "nothing":
            break
        case.target.unlink()
        case.target.write_bytes(FOREIGN)
        with pytest.raises(Exception, match=r"version_conflict|external_change_detected"):
            case.install()
        assert case.target.read_bytes() == FOREIGN
    else:
        pytest.fail("the install never got past its preparation")


@pytest.mark.parametrize("foreign", [FOREIGN, SAME_LENGTH])
@pytest.mark.parametrize("when", ["linked", "exchanging", "gap"])
def test_another_writers_object_survives_a_death_at_any_step(
    cases: Callable[..., Case], when: str, foreign: bytes
) -> None:
    """Their file is at the path or kept under its own id, and then it is reported."""
    if when == "gap" and _exchanges():
        pytest.skip("an exchange leaves no gap")
    found: list[str] = []
    for step in range(STEPS):
        case = cases(replaces=True, foreign=foreign)
        assert case.preimage is not None
        died = case.dies_before(step, intrude=when)
        content = case.content()
        answer = case.recover()
        assert case.target.read_bytes() == content
        if content == NEW:
            assert answer == "displaced"
            assert case.recover() == "displaced"
            assert case.kept(case.preimage) == OLD
            assert case.kept(displaced_version_id(case.preimage)) == foreign
        elif content == foreign:
            # Not installed. While the preimage is the old file's only name, it is kept.
            left = case.preimage in case.names("versions")
            assert answer == (UncertainInstall.INDETERMINATE if left else "nothing")
            assert not left or case.kept(case.preimage) == OLD
        else:
            assert (content, answer) == (OLD, "nothing")
        assert not {name for name in case.names("versions") if name.startswith(".install-")}
        found.append(answer)
        if not died:
            break
    else:
        pytest.fail("the install never finished")
    seen = {"displaced" if when == "exchanging" else UncertainInstall.INDETERMINATE}
    if when == "exchanging" and not _exchanges():
        seen.add(UncertainInstall.INDETERMINATE)  # died in the gap: their file is back
    assert set(found) == {"nothing", *seen}


def test_a_create_that_died_is_credited_only_for_its_own_object(cases: Callable[..., Case]) -> None:
    found: list[str] = []
    for step in range(STEPS):
        case = cases(replaces=False)
        died = case.dies_before(step)
        there = case.target.exists()
        answer = case.recover()
        assert case.target.exists() is there
        if answer == "installed":
            assert case.target.read_bytes() == NEW
            assert case.target.stat().st_nlink == 1
        else:
            assert answer == UncertainInstall.INDETERMINATE
        found.append(answer)
        if not died:
            break
    else:
        pytest.fail("the install never finished")
    assert "installed" in found


def test_equal_bytes_at_the_path_are_never_credited(cases: Callable[..., Case]) -> None:
    """Someone else wrote the same content: that is not this attempt's install."""
    case = cases(replaces=False)
    case.target.write_bytes(NEW)
    assert case.recover() == UncertainInstall.INDETERMINATE
    assert case.names("staging") == {f"{case.upload}.publication"}


def test_a_slot_that_may_be_an_only_copy_is_kept_and_named(cases: Callable[..., Case]) -> None:
    case = cases(replaces=True)
    assert case.preimage is not None
    versions = case.root / ".my-pa" / "versions"
    versions.mkdir(parents=True, exist_ok=True)
    slot = f".install-{case.preimage}"
    (versions / slot).write_bytes(FOREIGN)
    with pytest.raises(UncertainInstall) as caught:
        case.store.recover_upload(case.upload, "f", sha256=SHA, preimage_version_id=case.preimage)
    assert caught.value.code == UncertainInstall.INDETERMINATE
    assert caught.value.kept_names == (slot,)
    assert (versions / slot).read_bytes() == FOREIGN
    assert case.target.read_bytes() == OLD


@pytest.mark.parametrize("foreign", [FOREIGN, SAME_LENGTH])
def test_a_file_saved_between_the_death_and_the_recovery_costs_neither_file(
    cases: Callable[..., Case], foreign: bytes
) -> None:
    """The old file may by then have no name but the preimage's: it is never unlinked."""
    for step in range(STEPS):
        case = cases(replaces=True, foreign=foreign)
        assert case.preimage is not None
        died = case.dies_before(step)
        case.intrusion()
        preserved = case.preimage in case.names("versions")
        answer = case.recover()
        assert case.target.read_bytes() == foreign
        assert case.target.stat().st_nlink == 1
        assert answer in {
            *(() if preserved else ("nothing",)),
            *((UncertainInstall.INDETERMINATE, UncertainInstall.UNVERIFIED) if preserved else ()),
        }
        assert not preserved or case.kept(case.preimage) == OLD
        if not died:
            break
    else:
        pytest.fail("the install never finished")


@pytest.mark.parametrize("when", [None, "linked", "exchanging", "gap"])
def test_a_recovery_that_dies_is_finished_by_the_next(
    cases: Callable[..., Case], when: str | None
) -> None:
    """At every step of recovering a death at every step."""
    if when == "gap" and _exchanges():
        pytest.skip("an exchange leaves no gap")
    for step in range(STEPS):
        for again in range(STEPS):
            case = cases(replaces=True)
            assert case.preimage is not None
            died = case.dies_before(step, intrude=when)
            content = case.content()
            stopped = case.recovery_dies_before(again)
            answer = case.recover()
            assert case.target.read_bytes() == content
            assert case.target.stat().st_nlink == 1
            versions = case.names("versions")
            if content == NEW:
                assert case.kept(case.preimage) == OLD
                shown = {"installed", UncertainInstall.UNVERIFIED}
                assert answer in ({"displaced"} if when == "exchanging" else shown)
                assert case.names("staging") == set()
            elif content == OLD:
                assert (answer, versions) == ("nothing", set())
            else:
                assert answer in {"nothing", UncertainInstall.INDETERMINATE}
                assert case.preimage not in versions or case.kept(case.preimage) == OLD
            assert not {name for name in versions if name.startswith(".install-")}
            if not stopped:
                break
        else:
            pytest.fail("the recovery never finished")
        if not died:
            break
    else:
        pytest.fail("the install never finished")


@pytest.mark.parametrize("replaces", [False, True])
def test_an_install_is_reported_only_once_it_is_durable(
    cases: Callable[..., Case], monkeypatch: pytest.MonkeyPatch, replaces: bool
) -> None:
    """What was named is synced before the staging name goes, and a failed sync is no proof."""
    fsync, unlink = os.fsync, os.unlink
    done: list[object] = []
    failing: list[int] = []

    def syncing(descriptor: int) -> None:
        synced = sum(isinstance(each, int) for each in done)
        done.append(os.fstat(descriptor).st_ino)
        if synced in failing:
            raise OSError(errno.EIO, "injected")
        fsync(descriptor)

    def unlinking(name: str, **where: int) -> None:
        done.append(name)
        unlink(name, **where)

    installs = 0
    for step in range(STEPS):
        case = cases(replaces=replaces)
        died = case.dies_before(step)
        done.clear()
        with monkeypatch.context() as patched:
            patched.setattr(os, "fsync", syncing)
            patched.setattr(os, "unlink", unlinking)
            answer = case.recover()
        if answer == "installed":
            installs += 1
            control = case.root / ".my-pa"
            changed = {case.root.stat().st_ino}
            if replaces:
                changed.add((control / "versions").stat().st_ino)
            last = done.index(f"{case.upload}.publication")
            assert changed <= set(done[:last])
            assert (control / "staging").stat().st_ino in done[last:]
            syncs = sum(isinstance(each, int) for each in done)
            assert syncs == len(changed) + 1
            for number in range(syncs):
                failing[:] = [number]
                other = cases(replaces=replaces)
                other.dies_before(step)
                done.clear()
                with monkeypatch.context() as patched:
                    patched.setattr(os, "fsync", syncing)
                    assert other.recover() == UncertainInstall.UNVERIFIED
                assert other.target.read_bytes() == NEW
                assert other.target.stat().st_nlink == 1
                assert other.preimage is None or other.kept(other.preimage) == OLD
            failing.clear()
        if not died:
            break
    assert installs


@pytest.mark.parametrize("stuck", ["staging", "slot"])
def test_a_leftover_name_that_will_not_go_is_not_verified(
    cases: Callable[..., Case], monkeypatch: pytest.MonkeyPatch, stuck: str
) -> None:
    unlink, met = os.unlink, 0
    for step in range(STEPS):
        case = cases(replaces=True)
        name = f"{case.upload}.publication" if stuck == "staging" else case.came_out()
        died = case.dies_before(step)

        def failing(which: str, *, name: str = name, **where: int) -> None:
            if which == name:
                raise OSError(errno.EIO, "injected")
            unlink(which, **where)

        there = name in case.names("staging") | case.names("versions")
        if case.content() == NEW and there:
            met += 1
            with monkeypatch.context() as patched:
                patched.setattr(os, "unlink", failing)
                assert case.recover() == UncertainInstall.UNVERIFIED
            # What could be tidied was: only a name that would not go is left.
            left = {each for each in case.names("staging") if each.endswith(".publication")}
            assert left == ({name} if stuck == "staging" else set())
        if not died:
            break
    assert met


def test_a_displacement_says_when_it_may_not_be_durable(
    cases: Callable[..., Case], monkeypatch: pytest.MonkeyPatch
) -> None:
    clean, fsync = [], os.fsync
    for broken in (False, True):
        for step in range(STEPS):
            case = cases(replaces=True)
            case.dies_before(step, intrude="exchanging")
            if case.content() == NEW:
                break
        root = case.root.stat().st_ino

        def failing(descriptor: int, *, root: int = root) -> None:
            if os.fstat(descriptor).st_ino == root:
                raise OSError(errno.EIO, "injected")
            fsync(descriptor)

        with monkeypatch.context() as patched:
            if broken:
                patched.setattr(os, "fsync", failing)
            with pytest.raises(ExternalChangeDisplaced) as caught:
                case.store.recover_upload(
                    case.upload, "f", sha256=SHA, preimage_version_id=case.preimage
                )
        clean.append(caught.value.cleanup_complete)
    assert clean == [True, False]


def test_our_own_bytes_in_the_slot_are_not_another_writers(cases: Callable[..., Case]) -> None:
    """The staged file was removed by hand after the death: the old file is still at its path."""
    linked = 0
    for step in range(STEPS):
        case = cases(replaces=True)
        died = case.dies_before(step)
        staged = case.root / ".my-pa" / "staging" / f"{case.upload}.publication"
        staged.unlink(missing_ok=True)
        content, preserved = case.content(), case.preimage in case.names("versions")
        answer = case.recover()
        assert case.target.read_bytes() == content
        if content == NEW:
            assert answer == UncertainInstall.UNVERIFIED
        elif preserved:
            linked += 1
            assert (answer, case.names("versions")) == ("nothing", set())
        else:
            assert answer == UncertainInstall.INDETERMINATE
        assert case.target.stat().st_nlink == 1
        if not died:
            break
    assert linked


def test_another_writers_equal_bytes_survive_an_old_file_that_is_back(
    cases: Callable[..., Case],
) -> None:
    """They came out of an exchange; that the old file has its name again does not undo that."""
    met = 0
    for step in range(STEPS):
        case = cases(replaces=True, foreign=NEW)
        assert case.preimage is not None
        died = case.dies_before(step, intrude="exchanging")
        control = case.root / ".my-pa"
        staged = control / "staging" / f"{case.upload}.publication"
        exchanged = staged.exists() and case.target.exists() and staged.samefile(case.target)
        if exchanged and case.came_out() in case.names("versions"):
            met += 1
            back = case.root / "back"
            os.link(control / "versions" / case.preimage, back)
            back.replace(case.target)
            with pytest.raises(ExternalChangeDisplaced) as caught:
                case.store.recover_upload(
                    case.upload, "f", sha256=SHA, preimage_version_id=case.preimage
                )
            assert case.kept(caught.value.displaced_version_id) == NEW
            assert case.target.read_bytes() == OLD
        if not died:
            break
    assert met


@pytest.mark.parametrize("change", ["edited", "linked"])
def test_a_created_file_changed_after_the_death_is_not_verified(
    cases: Callable[..., Case], change: str
) -> None:
    """It is this attempt's object, but no longer as it was installed."""
    met = 0
    for step in range(STEPS):
        case = cases(replaces=False)
        died = case.dies_before(step)
        if case.target.exists() and case.names("staging"):
            met += 1
            if change == "edited":
                case.target.write_bytes(FOREIGN)
            else:
                os.link(case.target, case.root / "second")
            assert case.recover() == UncertainInstall.UNVERIFIED
            assert case.target.read_bytes() == (FOREIGN if change == "edited" else NEW)
        if not died:
            break
    assert met


def test_unknown_bytes_in_the_slot_are_kept_beside_an_untouched_file(
    cases: Callable[..., Case],
) -> None:
    """The staged file was removed by hand, so nothing says whose bytes they are."""
    case = cases(replaces=True)
    assert case.preimage is not None
    versions = case.root / ".my-pa" / "versions"
    versions.mkdir(parents=True, exist_ok=True)
    slot = f".install-{case.preimage}"
    os.link(case.target, versions / case.preimage)
    (versions / slot).write_bytes(FOREIGN)
    (case.root / ".my-pa" / "staging" / f"{case.upload}.publication").unlink()
    with pytest.raises(UncertainInstall) as caught:
        case.store.recover_upload(case.upload, "f", sha256=SHA, preimage_version_id=case.preimage)
    assert caught.value.code == UncertainInstall.INDETERMINATE
    assert caught.value.kept_names == (slot,)
    assert case.names("versions") == {slot}
    assert case.target.stat().st_nlink == 1


def test_a_file_missing_after_a_death_waits_for_a_volume_that_renames(
    cases: Callable[..., Case], monkeypatch: pytest.MonkeyPatch
) -> None:
    """It is put back by a later try; no answer is given, and nothing is tidied, before that."""
    if _exchanges():
        pytest.skip("an exchange leaves no gap")
    met, renames = 0, module._rename_at

    def fails(flag: int, *names: Any) -> None:  # noqa: ANN401
        raise OSError(errno.EIO, "injected")

    for step in range(STEPS):
        case = cases(replaces=True)
        died = case.dies_before(step)
        if not case.target.exists():
            met += 1
            before = case.names("versions")
            monkeypatch.setattr(module, "_rename_at", fails)
            with pytest.raises(FileWorkspaceUnavailableError):
                case.recover()
            assert case.names("versions") == before
            monkeypatch.setattr(module, "_rename_at", renames)
            assert case.recover() == "nothing"
            assert case.target.read_bytes() == OLD
        if not died:
            break
    assert met == 1


@pytest.mark.parametrize("gone", ["directory", "preimage"])
def test_what_was_moved_out_is_kept_and_named_when_it_cannot_go_back(
    cases: Callable[..., Case], gone: str
) -> None:
    if _exchanges():
        pytest.skip("an exchange leaves no gap")
    for step in range(STEPS):
        case = cases(replaces=True)
        case.dies_before(step)
        if not case.target.exists():
            break
    assert case.preimage is not None
    versions, slot = case.root / ".my-pa" / "versions", f".install-{case.preimage}"
    if gone == "preimage":
        (versions / case.preimage).unlink()
        case.target.write_bytes(FOREIGN)  # and someone has the name
    path = "gone/f" if gone == "directory" else "f"
    with pytest.raises(UncertainInstall) as caught:
        case.store.recover_upload(case.upload, path, sha256=SHA, preimage_version_id=case.preimage)
    assert caught.value.code == UncertainInstall.INDETERMINATE
    assert {slot, f"{slot}.out"} <= set(caught.value.kept_names)
    # With the preimage there, its history row is the record of where the old file is.
    known = gone == "directory"
    assert caught.value.preimage_version_id == (case.preimage if known else None)
    assert (case.preimage in caught.value.kept_names) is known
    assert (versions / f"{slot}.out").read_bytes() == OLD


@pytest.mark.parametrize(
    "failing", ["out", "in", "in-and-back", "in-and-back-once", "out-lies", "in-lies"]
)
def test_a_rename_that_fails_leaves_the_old_file_or_says_where_it_is(
    cases: Callable[..., Case], monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """The process lives: the old file goes back by itself, whichever rename failed."""
    if _exchanges():
        pytest.skip("an exchange leaves no gap")
    case, renames = cases(replaces=True), module._rename_at
    assert case.preimage is not None

    def broken(flag: int, source: int, name: str, target: int, target_name: str) -> None:
        out, into = name == "f", target_name == "f"
        lies = failing.endswith("lies")
        if lies or not ((failing == "out" and out) or (failing != "out" and into)):
            renames(flag, source, name, target, target_name)
        if (out and failing.startswith("out")) or (
            into
            and failing.startswith("in")
            and (failing.startswith("in-and-back") or "out" not in name)
        ):
            raise OSError(errno.EIO, "injected")

    refused: list[str] = []

    def once(flag: int, source: int, name: str, target: int, target_name: str) -> None:
        if name.endswith(".out") and target_name == "f":
            refused.append(name)
        tried_again = failing == "in-and-back-once" and len(refused) == 2
        if (failing == "in" and name.endswith(".out")) or tried_again:
            renames(flag, source, name, target, target_name)
        else:
            broken(flag, source, name, target, target_name)

    monkeypatch.setattr(module, "_rename_at", once)
    if failing == "in-lies":
        case.install()
        assert case.target.read_bytes() == NEW and case.kept(case.preimage) == OLD
        assert case.names("versions") == {case.preimage}
        return
    if failing == "in-and-back":
        with pytest.raises(UncertainInstall) as caught:
            case.install()
        slot = f".install-{case.preimage}"
        assert caught.value.kept_names == (slot, f"{slot}.out")
        assert not case.target.exists() and case.content() == OLD
        return
    with pytest.raises(FileWorkspaceUnavailableError):
        case.install()
    assert case.target.read_bytes() == OLD and case.target.stat().st_nlink == 1
    assert case.names("versions") == set()
    assert case.names("staging") == {f"{case.upload}.publication"}


def test_a_file_put_back_is_durable_in_both_folders(
    cases: Callable[..., Case], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Else a power loss could bring back the names as they were in the gap."""
    if _exchanges():
        pytest.skip("an exchange leaves no gap")
    case, renames, syncs = cases(replaces=True), module._rename_at, os.fsync
    back, synced = [False], set[int]()

    def fails(flag: int, source: int, name: str, target: int, target_name: str) -> None:
        if target_name == "f" and not name.endswith(".out"):
            raise OSError(errno.EIO, "injected")
        renames(flag, source, name, target, target_name)
        back[0] = back[0] or target_name == "f"

    def fsync(descriptor: int) -> None:
        syncs(descriptor)
        # What is synced after the slot is tidied away would come too late to count.
        if back[0] and f".install-{case.preimage}" in case.names("versions"):
            synced.add(os.fstat(descriptor).st_ino)

    monkeypatch.setattr(module, "_rename_at", fails)
    monkeypatch.setattr(module.os, "fsync", fsync)
    with pytest.raises(FileWorkspaceUnavailableError):
        case.install()
    assert case.target.read_bytes() == OLD
    versions = case.root / ".my-pa" / "versions"
    assert {case.root.stat().st_ino, versions.stat().st_ino} <= synced


def test_a_file_that_cannot_be_looked_at_in_the_gap_is_put_back(
    cases: Callable[..., Case], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The install failed and the names cannot be read: going back overwrites nothing."""
    if _exchanges():
        pytest.skip("an exchange leaves no gap")
    case, renames, looks = cases(replaces=True), module._rename_at, module.os.stat
    blind: list[str] = []

    def fails(flag: int, source: int, name: str, target: int, target_name: str) -> None:
        if target_name == "f" and not name.endswith(".out"):
            blind.append(name)
            raise OSError(errno.EIO, "injected")
        renames(flag, source, name, target, target_name)

    def stat(path: Any, **more: Any) -> os.stat_result:  # noqa: ANN401
        if len(blind) == 1 and str(path).endswith(".out"):
            blind.append(path)
            raise OSError(errno.EIO, "injected")
        return looks(path, **more)

    monkeypatch.setattr(module, "_rename_at", fails)
    monkeypatch.setattr(module.os, "stat", stat)
    with pytest.raises(FileWorkspaceUnavailableError):
        case.install()
    assert len(blind) == 2
    assert case.target.read_bytes() == OLD and case.target.stat().st_nlink == 1
    assert case.names("versions") == set()


def test_a_volume_with_neither_kind_of_rename_refuses_a_replacement(
    cases: Callable[..., Case], monkeypatch: pytest.MonkeyPatch
) -> None:
    case = cases(replaces=True)

    def refused(_flag: int, *_names: Any) -> None:  # noqa: ANN401
        raise OSError(errno.EINVAL, os.strerror(errno.EINVAL))

    monkeypatch.setattr(module, "_rename_at", refused)
    before = case.target.stat()
    with pytest.raises(StrategyRefusal):
        case.install()
    after = case.target.stat()
    assert (after.st_ino, after.st_nlink, case.target.read_bytes()) == (before.st_ino, 1, OLD)
    assert case.names("versions") == set()
    assert case.store.publication_support().conditional_replace is False

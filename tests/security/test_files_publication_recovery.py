"""BWFP WP4: a publication install that dies at any step is settled from the names it left.

A forked child runs the real `publish_upload` and exits before its Nth change to
the filesystem, for every N until one call finishes. The parent then recovers.
Nothing here is simulated but the death.
"""

from __future__ import annotations

import hashlib
import os
import secrets
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.files.publication import (
    ExternalChangeDisplaced,
    PublicationBinding,
    ReplacementStrategy,
    UncertainInstall,
    attempt_preimage_id,
    displaced_version_id,
)
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.file_workspace import store as module
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore

OLD, NEW, FOREIGN = b"the old content", b"the new content, longer", b"another writer's"
SHA = hashlib.sha256(NEW).hexdigest()
#: More steps than any install takes; every loop must end well before it.
STEPS = 40


class Case:
    """One target, one staged object, and what recovering the attempt concluded."""

    def __init__(self, root: Path, *, replaces: bool) -> None:
        root.mkdir()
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
        child = os.fork()
        if child == 0:  # pragma: no cover - another process
            try:
                _arm(step, self.intrusion, intrude, self.preimage)
                self.install()
            except (ExternalChangeDisplaced, FilesRefusal):
                os._exit(0)  # an answer: the call ended
            except BaseException:
                os._exit(3)
            os._exit(0)
        code = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
        assert code in (0, 9), code
        return code == 9

    def intrusion(self) -> None:
        """Someone else saves the file, the usual way: a new object renamed over it."""
        other = self.root / "theirs"
        other.write_bytes(FOREIGN)
        other.replace(self.target)

    def recover(self) -> str:
        try:
            done = self.store.recover_upload(
                self.upload, "f", sha256=SHA, preimage_version_id=self.preimage
            )
        except ExternalChangeDisplaced as displaced:
            assert displaced.preimage_version_id == self.preimage
            assert self.kept(displaced.displaced_version_id) == FOREIGN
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

    def names(self, area: str) -> set[str]:
        directory = self.root / ".my-pa" / area
        return {each.name for each in directory.iterdir()} if directory.exists() else set()

    def kept(self, version_id: str) -> bytes:
        path = self.root / ".my-pa" / "versions" / version_id
        assert path.stat().st_nlink == 1
        return path.read_bytes()


def _arm(step: int, intrusion: Callable[[], None], when: str | None, preimage: str | None) -> None:
    """Exit before change number `step`; intrude after the preimage link, or before the exchange."""
    seen = 0

    def counted(call: Callable[..., Any]) -> Callable[..., Any]:
        def changes(*arguments: Any, **named: Any) -> Any:  # noqa: ANN401 - any os call
            nonlocal seen
            if seen == step:
                os._exit(9)
            seen += 1
            before = seen
            if when == "exchanging" and call is rename and arguments[-1] == "f":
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


@pytest.fixture
def cases(tmp_path: Path) -> Iterator[Callable[..., Case]]:
    made = 0

    def case(*, replaces: bool) -> Case:
        nonlocal made
        made += 1
        return Case(tmp_path / f"root-{made}", replaces=replaces)

    yield case


def test_a_replace_that_died_anywhere_is_settled_without_doubt(cases: Callable[..., Case]) -> None:
    """AC-06: nothing happened, or it is installed and the old file is history. Never a guess."""
    found: list[str] = []
    for step in range(STEPS):
        case = cases(replaces=True)
        assert case.preimage is not None
        died = case.dies_before(step)
        content = case.target.read_bytes()  # the name is never absent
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


@pytest.mark.parametrize("when", ["linked", "exchanging"])
def test_another_writers_object_survives_a_death_at_any_step(
    cases: Callable[..., Case], when: str
) -> None:
    """Their file is at the path or kept under its own id, and then it is reported."""
    found: list[str] = []
    for step in range(STEPS):
        case = cases(replaces=True)
        assert case.preimage is not None
        died = case.dies_before(step, intrude=when)
        content = case.target.read_bytes()
        answer = case.recover()
        assert case.target.read_bytes() == content
        if content == NEW:
            assert answer == "displaced"
            assert case.recover() == "displaced"
            assert case.kept(case.preimage) == OLD
            assert case.kept(displaced_version_id(case.preimage)) == FOREIGN
        elif content == FOREIGN:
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
    seen = "displaced" if when == "exchanging" else UncertainInstall.INDETERMINATE
    assert set(found) == {"nothing", seen}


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

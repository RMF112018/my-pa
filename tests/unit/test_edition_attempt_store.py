"""MPI-DDEP I04: the attempt records' folder is proven at every use, or nothing is sent.

The real adapter with a stand-in for the client. A missing mount is played by putting
another folder in place; the same with real mounts is in the Linux run.
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from my_pa.contracts.ports import NotCreatedError, NotebookDeliveryError
from my_pa.infrastructure.meeting_notebooks import edition_rmapi
from my_pa.infrastructure.meeting_notebooks.edition_rmapi import EditionRmapi, make_attempt_store

FOLDER, PATH, PDF = "/Synthetic/Notebooks", "/Synthetic/Notebooks/One", b"%PDF-synthetic"


class Fixture:
    def __init__(self, root: Path) -> None:
        self.root, self.starts = root, root / "starts"
        self.answer = root / "answer"
        self.answer.write_text("uploading: [One]...OK")
        self.store = root / "attempts"
        self.store.mkdir()
        self.store_id = make_attempt_store(self.store)
        client = root / "client.sh"
        client.write_text(
            f'#!/bin/sh\necho "$1" >> "{self.starts}"\ncat "{self.answer}"\n'
            f'test ! -f "{root}/fails"\n'
        )
        client.chmod(0o700)
        config = root / "rmapi.conf"
        config.write_text("devicetoken: synthetic\nusertoken: synthetic\n")
        config.chmod(0o600)
        self.adapter = EditionRmapi(
            folder=FOLDER, folder_id="folder-1", owner=lambda path: "ned_1", attempts=self.store,
            store_id=self.store_id, admitted=True, config_path=config, binary=str(client),
            timeout_seconds=10, cache_root=root / "cache",
        )  # fmt: skip

    def send(self) -> None:
        self.adapter.create(FOLDER, "One", PDF, seconds=10)

    @property
    def sent(self) -> int:
        return self.starts.read_text().count("put") if self.starts.exists() else 0

    def records(self, folder: Path | None = None) -> list[Path]:
        return [p for p in (folder or self.store).iterdir() if p.name != "store-id"]


@pytest.fixture
def made(tmp_path: Path) -> Fixture:
    return Fixture(tmp_path)


def gone(f: Fixture) -> None:
    f.store.rename(f.root / "elsewhere")


def empty(f: Fixture) -> None:
    gone(f)
    f.store.mkdir(mode=0o700)


def another(f: Fixture) -> None:
    empty(f)
    make_attempt_store(f.store)


def open_to_others(f: Fixture) -> None:
    f.store.chmod(0o755)


def read_only(f: Fixture) -> None:
    f.store.chmod(0o500)


def link(f: Fixture) -> None:
    gone(f)
    f.store.symlink_to(f.root / "elsewhere")


def marker_is_a_link(f: Fixture) -> None:
    (f.store / "store-id").rename(f.root / "id")
    (f.store / "store-id").symlink_to(f.root / "id")


LOST = [gone, empty, another, open_to_others, read_only, link, marker_is_a_link]


@pytest.mark.parametrize("lose", LOST)
def test_without_the_expected_store_nothing_is_started(
    made: Fixture, lose: Callable[[Fixture], None]
) -> None:
    lose(made)
    with pytest.raises(NotCreatedError) as refused:
        made.send()
    assert (refused.value.code, made.sent) == ("attempt_not_recorded", 0)
    if made.store.is_dir() and not made.store.is_symlink():
        made.store.chmod(0o700)
        assert made.records() == []


@pytest.mark.parametrize("lose", LOST)
def test_a_store_lost_during_the_sending_leaves_it_uncertain_and_never_sends_twice(
    made: Fixture, lose: Callable[[Fixture], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    real = EditionRmapi._run

    def then_lost(self: EditionRmapi, args: tuple[str, ...], **more: object) -> object:
        done = real(self, args, **more)  # type: ignore[arg-type]
        lose(made)
        return done

    monkeypatch.setattr(EditionRmapi, "_run", then_lost)
    with pytest.raises(NotebookDeliveryError) as unsure:
        made.send()
    assert not isinstance(unsure.value, NotCreatedError)
    assert (unsure.value.code, made.sent) == ("identity_unrecorded", 1)
    monkeypatch.setattr(EditionRmapi, "_run", real)
    assert made.adapter._attempt(PATH) is None  # so it is never confirmed
    with pytest.raises(NotebookDeliveryError):
        made.send()
    assert made.sent == 1


def test_a_store_that_comes_back_still_knows_the_attempt(made: Fixture) -> None:
    made.send()
    gone(made)
    assert made.adapter._attempt(PATH) is None
    (made.root / "elsewhere").rename(made.store)
    kept = made.adapter._attempt(PATH)
    assert kept is not None and kept.acknowledged
    with pytest.raises(NotebookDeliveryError, match="already_attempted"):
        made.send()
    assert made.sent == 1


def test_a_refusal_that_cannot_be_stored_keeps_the_path_taken(
    made: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    made.answer.write_text("Error: entry already exists")
    (made.root / "fails").touch()
    real = EditionRmapi._run

    def then_lost(self: EditionRmapi, args: tuple[str, ...], **more: object) -> object:
        done = real(self, args, **more)  # type: ignore[arg-type]
        gone(made)
        return done

    monkeypatch.setattr(EditionRmapi, "_run", then_lost)
    with pytest.raises(NotCreatedError, match="name_taken"):
        made.send()
    monkeypatch.setattr(EditionRmapi, "_run", real)
    (made.root / "elsewhere").rename(made.store)
    with pytest.raises(NotebookDeliveryError, match="already_attempted"):
        made.send()
    assert made.sent == 1


def test_a_refusal_frees_the_path(made: Fixture) -> None:
    made.answer.write_text("Error: entry already exists")
    (made.root / "fails").touch()
    for _ in range(2):
        with pytest.raises(NotCreatedError, match="name_taken"):
            made.send()
    assert (made.sent, made.records()) == (2, [])


@pytest.mark.parametrize("failing", [1, 2])
def test_a_record_that_does_not_reach_the_disk_stops_the_sending(
    made: Fixture, failing: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file's own flush, then the folder's."""
    calls: list[int] = []
    real = os.fsync

    def fails(handle: int) -> None:
        calls.append(handle)
        if len(calls) == failing:
            raise OSError("synthetic")
        real(handle)

    monkeypatch.setattr(edition_rmapi.os, "fsync", fails)
    with pytest.raises(NotCreatedError, match="attempt_not_recorded"):
        made.send()
    assert (made.sent, made.records()) == (0, [])
    made.send()
    assert made.sent == 1


def test_the_record_survives_the_process(made: Fixture) -> None:
    made.send()
    (record,) = made.records()
    seen = subprocess.run(["/bin/cat", str(record)], capture_output=True, check=True)  # noqa: S603
    row = json.loads(seen.stdout)
    assert (row["path"], row["acknowledged"], row["edition"]) == (PATH, True, "ned_1")
    assert record.stat().st_mode & 0o777 == 0o600


def test_a_store_is_made_once_and_only_in_an_empty_folder(tmp_path: Path) -> None:
    folder = tmp_path / "store"
    folder.mkdir()
    (folder / "something").touch()
    with pytest.raises(ValueError, match="not empty"):
        make_attempt_store(folder)
    (folder / "something").unlink()
    assert len(make_attempt_store(folder)) == 36
    with pytest.raises(ValueError, match="not empty"):
        make_attempt_store(folder)


def test_without_a_known_id_the_adapter_is_not_built(made: Fixture) -> None:
    with pytest.raises(ValueError, match="known id"):
        EditionRmapi(
            folder=FOLDER, folder_id="f", owner=lambda path: None, attempts=made.store,
            store_id="", config_path=made.root / "rmapi.conf",
        )  # fmt: skip


class Mirror:
    """The attempts as the database has them."""

    def __init__(self) -> None:
        self.rows: dict[str, edition_rmapi.Attempt] = {}
        self.down = False

    def begin(self, attempt: edition_rmapi.Attempt) -> None:
        if self.down:
            raise OSError
        if attempt.path in self.rows:
            raise FileExistsError
        self.rows[attempt.path] = attempt

    def acknowledge(self, attempt: edition_rmapi.Attempt) -> None:
        if self.down:
            raise OSError

    def forget(self, path: str) -> None:
        if self.down:
            raise OSError
        self.rows.pop(path, None)


def test_a_volume_that_was_made_anew_does_not_free_a_path(made: Fixture) -> None:
    made.adapter._mirror = Mirror()
    made.send()
    gone(made)
    made.store.mkdir(mode=0o700)
    made.adapter._store_id = make_attempt_store(made.store)  # and the setting was changed too
    with pytest.raises(NotebookDeliveryError, match="already_attempted") as unsure:
        made.send()
    assert not isinstance(unsure.value, NotCreatedError) and made.sent == 1
    assert made.adapter._attempt(PATH) is None  # it stays uncertain, and is never confirmed


def test_without_the_database_nothing_is_started(made: Fixture) -> None:
    made.adapter._mirror = mirror = Mirror()
    mirror.down = True
    with pytest.raises(NotCreatedError, match="attempt_not_recorded"):
        made.send()
    assert made.sent == 0 and made.records() == []


def test_a_refusal_and_a_lost_volume_free_the_path_in_the_database_as_well(made: Fixture) -> None:
    made.adapter._mirror = mirror = Mirror()
    empty(made)
    with pytest.raises(NotCreatedError, match="attempt_not_recorded"):
        made.send()
    assert mirror.rows == {} and made.sent == 0
    made.store.rmdir()
    (made.root / "elsewhere").rename(made.store)
    made.answer.write_text("Error: entry already exists")
    (made.root / "fails").touch()
    with pytest.raises(NotCreatedError, match="name_taken"):
        made.send()
    assert mirror.rows == {} and made.records() == []


def test_the_fault_of_a_folder_is_named(made: Fixture) -> None:
    fault = edition_rmapi.attempt_store_fault
    assert fault(made.store, made.store_id) is None
    assert fault(made.store, "") == "attempts_volume_is_another"
    made.store.chmod(0o755)
    assert fault(made.store, made.store_id) == "attempts_volume_open_to_others"
    made.store.chmod(0o700)
    another(made)
    assert fault(made.store, made.store_id) == "attempts_volume_is_another"
    (made.store / "store-id").unlink()
    assert fault(made.store, made.store_id) == "attempts_volume_missing"

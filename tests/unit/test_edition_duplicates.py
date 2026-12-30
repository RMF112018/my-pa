"""The upload rule through the real adapter: never replace, find and report a duplicate.

The client is a stand-in that stores, lists and gives back documents as the real one does, and
lets a test put a second document of the same name beside ours. Nothing reaches a cloud.
"""

from __future__ import annotations

import hashlib
import json
import sys
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest

from my_pa.contracts.ports import NotCreatedError, NotebookDeliveryError
from my_pa.infrastructure.meeting_notebooks.edition_rmapi import EditionRmapi, make_attempt_store
from my_pa.infrastructure.persistence import meeting_notebook_editions as stored
from tests.unit.test_meeting_notebook_editions import MINUTE, Document, World

FOLDER, NAME, PDF = "/Synthetic/Notebooks", "One", b"%PDF-synthetic"
PATH = f"{FOLDER}/{NAME}"
_CLIENT = """#!{python}
import json, pathlib, shutil, sys, zipfile
root, tree = pathlib.Path({root!r}), pathlib.Path({tree!r})
rows = json.loads((root / "rows").read_text())
args = [one for one in sys.argv[1:] if one not in ("-json", "-ni")]
with (root / "calls").open("a") as log:
    log.write(args[0] + "\\n")
if args[0] == "put":
    inside = zipfile.ZipFile(args[1]).namelist()[0].partition(".")[0]
    shutil.copy(args[1], root / (inside + ".rmdoc"))
    rows.append([inside, "DocumentType", pathlib.Path(args[1]).stem])
    (root / "rows").write_text(json.dumps(rows))
    print("uploading: [x]...OK")
elif args[0] == "ls":
    tree.parent.mkdir(parents=True, exist_ok=True)
    tree.write_text(json.dumps({{"Docs": [
        {{"DocumentID": r[0], "Hash": "h-" + r[0], "Metadata": {{"visibleName": r[2]}}}}
        for r in rows]}}))
    print(json.dumps([{{"id": r[0], "version": 0, "modifiedClient": "t", "type": r[1],
                       "name": r[2], "parent": "folder-1"}} for r in rows]))
elif args[0] == "stat":
    print(json.dumps({{"ID": "folder-1", "Version": 0, "ModifiedClient": "t"}}))
elif args[0] == "get":
    shutil.copy(root / (args[2] + ".rmdoc"), "read.rmdoc")
"""


class Cloud:
    def __init__(self, root: Path) -> None:
        self.root = root / "cloud"
        self.root.mkdir()
        (self.root / "rows").write_text("[]")
        attempts = root / "attempts"
        attempts.mkdir()
        config = root / "rmapi.conf"
        config.write_text("devicetoken: synthetic\nusertoken: synthetic\n")
        config.chmod(0o600)
        client = root / "client"
        self.adapter = EditionRmapi(
            folder=FOLDER, folder_id="folder-1", owner=lambda path: "ned_1", attempts=attempts,
            store_id=make_attempt_store(attempts), admitted=True, config_path=config,
            binary=str(client), timeout_seconds=30, cache_root=root / "cache",
        )  # fmt: skip
        tree = self.adapter._cache / "rmapi" / "tree.cache"
        client.write_text(
            _CLIENT.format(python=sys.executable, root=str(self.root), tree=str(tree))
        )
        client.chmod(0o700)

    @property
    def rows(self) -> list[list[str]]:
        found: list[list[str]] = json.loads((self.root / "rows").read_text())
        return found

    @property
    def calls(self) -> list[str]:
        return (self.root / "calls").read_text().split()

    def put_beside(self, *ids: str, kind: str = "DocumentType", first: bool = True) -> None:
        """Another writer's documents of the same name; listed before ours unless told."""
        new = [[one, kind, NAME] for one in ids]
        for one in ids:
            with zipfile.ZipFile(self.root / f"{one}.rmdoc", "w") as archive:
                archive.writestr(f"{one}.pdf", PDF)  # the very same bytes
        self.set([*new, *self.rows] if first else [*self.rows, *new])

    def set(self, rows: list[list[str]]) -> None:
        (self.root / "rows").write_text(json.dumps(rows))


@pytest.fixture
def cloud(tmp_path: Path) -> Cloud:
    return Cloud(tmp_path)


@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize("kind", ["DocumentType", "CollectionType"])
def test_ours_is_known_by_its_id_beside_others(cloud: Cloud, first: bool, kind: str) -> None:
    cloud.adapter.create(FOLDER, NAME, PDF, seconds=30)
    ((ours, _, _),) = cloud.rows
    seen = cloud.adapter.find(PATH)
    assert seen is not None and (seen.document_id, cloud.adapter.twins(PATH)) == (ours, 0)
    cloud.put_beside("twin-1", "twin-2", kind=kind, first=first)
    seen = cloud.adapter.find(PATH)
    assert seen is not None and (seen.document_id, cloud.adapter.twins(PATH)) == (ours, 2)
    assert cloud.adapter.content_sha256(PATH) == hashlib.sha256(PDF).hexdigest()
    assert cloud.calls.count("put") == 1 and set(cloud.calls) == {"put", "ls", "get"}
    assert len(cloud.rows) == 3


def test_without_the_upload_rule_the_adapter_itself_sends_nothing(cloud: Cloud) -> None:
    cloud.adapter._admitted = False
    with pytest.raises(NotCreatedError, match="upload_rule_not_set"):
        cloud.adapter.create(FOLDER, NAME, PDF, seconds=30)
    assert cloud.rows == [] and not (cloud.root / "calls").exists()
    assert [p.name for p in cloud.adapter._attempts.iterdir()] == ["store-id"]


def test_a_record_that_cannot_be_read_does_not_make_ours_another(cloud: Cloud) -> None:
    cloud.adapter.create(FOLDER, NAME, PDF, seconds=30)
    cloud.put_beside("twin-1")
    away = cloud.adapter._attempts.rename(cloud.adapter._attempts.with_name("away"))
    cloud.adapter._attempts.mkdir(mode=0o700)  # what a volume that is not mounted leaves
    assert cloud.adapter.find(PATH) is not None and cloud.adapter.twins(PATH) == 1
    with pytest.raises(NotebookDeliveryError, match="identity_unproven"):
        cloud.adapter.content_sha256(PATH)
    cloud.adapter._attempts.rmdir()
    away.rename(cloud.adapter._attempts)
    cloud.adapter.find(PATH)
    assert cloud.adapter.content_sha256(PATH) == hashlib.sha256(PDF).hexdigest()


def test_others_are_never_taken_for_ours(cloud: Cloud) -> None:
    cloud.adapter.create(FOLDER, NAME, PDF, seconds=30)
    cloud.set([])
    assert (cloud.adapter.find(PATH), cloud.adapter.twins(PATH)) == (None, 0)
    cloud.put_beside("twin-1")  # ours is gone and one of the same name and bytes is there
    seen = cloud.adapter.find(PATH)
    assert seen is not None and seen.document_id == "twin-1" and cloud.adapter.twins(PATH) == 1
    with pytest.raises(NotebookDeliveryError, match="identity_is_another"):
        cloud.adapter.content_sha256(PATH)
    cloud.put_beside("twin-2")
    seen = cloud.adapter.find(PATH)
    assert seen is not None and (seen.document_id, cloud.adapter.twins(PATH)) == ("ambiguous", 2)
    with pytest.raises(NotebookDeliveryError, match="ambiguous_name"):
        cloud.adapter.content_sha256(PATH)


def test_without_the_clients_ok_a_duplicate_settles_nothing(cloud: Cloud) -> None:
    cloud.adapter.create(FOLDER, NAME, PDF, seconds=30)
    (record,) = [p for p in cloud.adapter._attempts.iterdir() if p.name != "store-id"]
    record.write_text(json.dumps(json.loads(record.read_text()) | {"acknowledged": False}))
    cloud.put_beside("twin-1")
    seen = cloud.adapter.find(PATH)
    assert seen is not None and (seen.document_id, cloud.adapter.twins(PATH)) == ("ambiguous", 1)
    with pytest.raises(NotebookDeliveryError, match="ambiguous_name"):
        cloud.adapter.content_sha256(PATH)


def test_an_edition_from_before_the_count_is_still_read() -> None:
    world = World()
    path = world.delivered().remote_path
    world.cloud.others[path] = [Document("a", b"")]
    world.tick(16 * MINUTE)
    now = world.edition()
    body = json.loads(json.dumps(stored._body(now)))
    assert (stored._edition(body), now.remote_twins) == (now, 1)
    assert now.remote_twins_at == now.remote_checked_at
    del body["remote_twins"], body["remote_twins_at"]
    assert stored._edition(body) == replace(now, remote_twins=0, remote_twins_at=None)

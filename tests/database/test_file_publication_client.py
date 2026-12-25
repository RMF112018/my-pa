"""BWFP WP6: the reference client, from a folder to a receipt checked against the bytes."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from my_pa.application.file_publication_status import FilePublicationStatus
from my_pa.application.file_publication_worker import FilePublicationWorker
from my_pa.domain.files.publication import parse_inventory
from my_pa.domain.files.publication_ledger import PublicationLimits
from tests.database.test_file_publication_staging import WHO, Plane, make  # noqa: F401
from tests.database.test_file_publication_worker import Standing

pytestmark = pytest.mark.database

FOLDER = {
    "empty": b"",
    "notes/café.txt": "naïve — ünïcode\r\nsecond line\r\n".encode(),
    "notes/deep/a.md": b"# a\n",
    "bin/blob.dat": bytes(range(256)) * 2000,
    "bin/not-text": b"\xff\xfe\x00",
}


@pytest.fixture(scope="module")
def client() -> ModuleType:
    path = Path(__file__).parents[2] / "scripts" / "my_pa_publish.py"
    spec = importlib.util.spec_from_file_location("my_pa_publish", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _folder(base: Path, contents: dict[str, bytes]) -> Path:
    for name, content in contents.items():
        path = base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return base


def _pages(plane: Plane, name: str, size: int = 100) -> list[dict[str, Any]]:
    status = FilePublicationStatus(
        unit_of_work=plane.ledger._unit_of_work, limits=PublicationLimits()
    )
    pages: list[dict[str, Any]] = []
    while not pages or pages[-1]["next_cursor"] is not None:
        cursor = pages[-1]["next_cursor"] if pages else None
        pages.append(status.page(WHO, name, cursor=cursor, page_size=size))
    return pages


@pytest.mark.parametrize("more", [0, 95, 251], ids=["few", "hundred", "most"])
def test_a_folder_is_published_and_every_byte_is_proved(
    make: Callable[..., Plane],  # noqa: F811 - the fixture
    client: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    more: int,
) -> None:
    """AC-01 and AC-11, with a client that is started again half way."""
    plane = make()
    small = {f"many/{number % 7}/{number}.txt": f"{number}\n".encode() for number in range(more)}
    contents = {**FOLDER, **small}
    folder = _folder(tmp_path / "local", contents)
    asked = json.loads(json.dumps(client.prepare(folder, "mcp", "")))
    begun = plane.ledger.begin(WHO, asked)
    assert begun["manifest_sha256"] == client.manifest_sha256(asked)
    name = begun["publication_id"]

    calls = client.stage_calls(folder, asked, name)
    assert len(calls) == -(-len(contents) // 32)
    ways = {item["item_id"]: "text" in item for call in calls for item in call["items"]}
    named = {entry["relative_path"]: ways[entry["item_id"]] for entry in asked["entries"]}
    assert named == {path: not path.startswith("bin/") for path in contents}
    for call in calls:
        inline = {**call, "items": [item for item in call["items"] if "text" in item]}
        plane.staging.stage(WHO, inline)
    # Started again: the saved request finds the publication, its pages say what is left.
    assert plane.ledger.begin(WHO, asked) == {**begun, "replayed": True}
    (left,) = client.stage_calls(folder, asked, name, _pages(plane, name))
    assert [set(item) & {"text", "request_ticket"} for item in left["items"]] == [
        {"request_ticket"}
    ] * 2
    answer = plane.staging.stage(WHO, left)
    for each in answer["results"]:
        each["ticket"]["url"] = each["ticket"]["url"].partition(".invalid")[2]
    sent = client.upload_all(folder, asked, [answer], f"http://127.0.0.1:{plane.http.client.port}")
    assert set(sent.values()) == {"STAGED"} and len(sent) == 2
    unfinished = client.check(asked, _pages(plane, name))
    assert unfinished["verified"] == 0 and len(unfinished["problems"]) == len(contents)

    plane.ledger.finalize(WHO, name, begun["manifest_sha256"])
    FilePublicationWorker(
        name="worker-1",
        ledger=plane.ledger,
        workspaces=tuple(plane.ledger._spaces.values()),
        standing=Standing(principal_id=WHO.principal_id),
        remote_writes_enabled=True,
    ).run_once(WHO.principal_id)
    assert plane.visible() == contents
    pages = _pages(plane, name, 2 if more == 0 else 100)
    assert len(pages) > 1
    proved = client.check(asked, pages, plane.root)
    assert proved == {
        "publication_id": name,
        "state": "VERIFIED",
        "files": len(contents),
        "verified": len(contents),
        "attested_by": "bytes read back",
        "problems": [],
    }
    assert client.check(asked, pages)["attested_by"] == "service"

    # What is not proved is said: a file changed later, and one that is gone.
    copies = _folder(tmp_path / "copies", {**contents, "empty": b"not empty"})
    (copies / "bin/not-text").unlink()
    found = client.check(asked, pages, copies)
    assert found["verified"] == len(contents) - 2
    assert {each["relative_path"]: each["problem"] for each in found["problems"]} == {
        "empty": "the bytes read back are not the declared ones",
        "bin/not-text": "no copy to compare",
    }
    installed = [row for page in pages for row in page["rows"] if row["row"] == "item"]
    with monkeypatch.context() as wrong:
        wrong.setitem(installed[0]["receipt"], "sha256", "0" * 64)
        wrong.setitem(installed[1]["receipt"], "path", "somewhere/else")
        said = client.check(asked, pages)["problems"]
    assert [each["problem"] for each in said] == ["the receipt is not of the declared file"] * 2
    monkeypatch.setitem(pages[0], "revision", pages[0]["revision"] + 1)
    with pytest.raises(client.InputError, match="one moment"):
        client.check(asked, pages)
    with pytest.raises(client.InputError, match="last status page"):
        client.check(asked, pages[:-1])


# ---- without a server ----------------------------------------------------------------------


@pytest.mark.parametrize("wrong", ["link", "pipe", "none", "many"])
def test_a_folder_that_cannot_be_published_whole_is_refused(
    client: ModuleType, tmp_path: Path, wrong: str
) -> None:
    folder = _folder(tmp_path / "local", {"a": b"a"})
    if wrong == "link":
        (folder / "b").symlink_to("a")
    elif wrong == "pipe":
        os.mkfifo(folder / "b")
    elif wrong == "none":
        (folder / "a").unlink()
    else:
        _folder(folder, {f"m{number}": b"" for number in range(256)})
    with pytest.raises(client.InputError):
        client.prepare(folder, "mcp", "")


def test_a_folder_that_cannot_be_read_is_not_left_out(
    client: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = _folder(tmp_path / "local", {"a": b"a", "closed/b": b"b"})
    (folder / "closed").chmod(0)
    try:
        assert client.main(["prepare", str(folder), "--workspace", "mcp"]) == client.EXIT_INPUT
    finally:
        (folder / "closed").chmod(0o700)
    assert capsys.readouterr().out == ""


def test_a_file_that_became_a_link_is_not_sent(
    client: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _folder(tmp_path / "local", {"a": b"a"})
    asked = client.prepare(folder, "mcp", "")
    (tmp_path / "secret").write_bytes(b"secret")
    (folder / "a").unlink()
    (folder / "a").symlink_to(tmp_path / "secret")
    sent: list[object] = []
    files = client._files_client()
    monkeypatch.setattr(files, "upload_handle", lambda *a, **_more: sent.append(a) or {})
    monkeypatch.setattr(client, "_files_client", lambda: files)
    item = asked["entries"][0]["item_id"]
    url = "https://files.invalid/files/v1/uploads/fwupl_" + "0" * 32
    answers = [{"results": [{"item_id": item, "ticket": {"url": url, "token": "synthetic"}}]}]
    ended = client.upload_all(folder, asked, answers, "https://files.invalid")
    assert ended == {item: "the local file is not one that can be read"}
    assert sent == []


def test_what_it_prepares_is_a_valid_request(client: ModuleType, tmp_path: Path) -> None:
    folder = _folder(tmp_path / "local", FOLDER)
    version = "fv1_" + "a" * 64
    asked = client.prepare(folder, "mcp", "some/where", versions={"empty": version})
    inventory = parse_inventory(asked)
    assert inventory.manifest_sha256 == client.manifest_sha256(asked)
    replaced = [entry for entry in asked["entries"] if entry["intent"] == "replace"]
    assert [(entry["relative_path"], entry["expected_version"]) for entry in replaced] == [
        ("empty", version)
    ]
    with pytest.raises(client.InputError, match="not in the folder"):
        client.prepare(folder, "mcp", "", versions={"elsewhere": version})


def test_a_refused_upload_is_reported_without_its_ticket(
    client: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    folder = _folder(tmp_path / "local", {"a": b"a"})
    asked = client.prepare(folder, "mcp", "")
    saved = tmp_path / "begin.json"
    saved.write_text(json.dumps(asked))
    token = "gfwtk_" + "5" * 64
    ticket = {"url": "https://elsewhere.invalid/files/v1/uploads/fwupl_" + "0" * 32, "token": token}
    result = {"item_id": asked["entries"][0]["item_id"], "ticket": ticket}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps([{"results": [result]}])))
    argv = ["upload", str(folder), "--request", str(saved), "--origin", "https://files.invalid"]
    assert client.main(argv) == client.EXIT_UNPROVEN
    printed = capsys.readouterr()
    assert "names a different host" in printed.out
    assert token not in printed.out + printed.err

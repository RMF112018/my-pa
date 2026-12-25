#!/usr/bin/env python3
"""Reference client for `files.publication.*`: what to send, and what the answers prove.

    my_pa_publish.py prepare DIR --workspace mcp --root some/folder > begin.json
    my_pa_publish.py stage DIR --request begin.json --publication fwpub_... > calls.json
    CALLER | my_pa_publish.py upload DIR --request begin.json --origin https://HOST
    my_pa_publish.py check --request begin.json [--bytes COPY] < pages.json

Standard library only, beside `my_pa_files.py`, whose upload it uses. It does **not**
speak MCP: the caller sends each printed payload to the operation it is for and
gives the answers back. Nothing here writes a file.

* `prepare` prints the `files.publication.begin` payload for every regular file under
  DIR. Keep it: the same payload again answers the same publication, so it is also
  how a lost answer or a restarted client goes on. `--versions` is a JSON object
  `{relative path: current version}`; those files are replaced, the others created.
* `stage` prints the `files.publication.stage` payloads, inline text where a file is
  small UTF-8 and a ticket where it is not. With `--pages` (status pages) it leaves
  out what is staged and asks for the next generation of the rest.
* `upload` reads a JSON list of stage answers and sends each file a ticket was issued
  for. The tickets are read from standard input only and are never printed. Pipe the
  answers in and keep no copy: a ticket works for whoever has it.
* `check` reads a JSON list of status pages and compares them with the request: every
  file once, `verified`, with the declared path, length and SHA-256. `--bytes` names
  a folder of files downloaded again; each is hashed, which is the one proof that
  does not rest on the service's word. Exit 0 when all of it holds, 1 when not, 2
  when the pages do not cover the publication or are not of one moment.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import secrets
import stat
import sys
import time
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType
from typing import Any, BinaryIO, Final

MAX_FILES: Final = 256
STAGE_ITEMS: Final = 32
#: Text bytes in one stage call. The server allows more; escaped JSON can grow.
STAGE_TEXT_BYTES: Final = 96 * 1024
EXIT_OK, EXIT_UNPROVEN, EXIT_INPUT = 0, 1, 2
_REQUEST_FIELDS: Final = ("workspace_id", "destination_root", "schema_version", "entries")
_PUBLICATION: Final = re.compile(r"fwpub_[A-Za-z0-9]{8,64}")


class InputError(Exception):
    """What was given cannot be used; the message names no ticket."""


@contextmanager
def _opened(path: Path) -> Iterator[BinaryIO]:
    """A regular file, never through a symlink at its last name."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise InputError(f"not a regular file: {path.name}")
        yield handle


def _read(path: Path) -> bytes:
    with _opened(path) as handle:
        return handle.read()


def _digest(path: Path) -> tuple[int, str]:
    with _opened(path) as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
        return handle.tell(), digest


def inventory(folder: Path) -> list[str]:
    """Every file under `folder`, relative and sorted; anything else is refused, not skipped."""
    found: list[str] = []

    def unreadable(error: OSError) -> None:
        raise error

    for directory, names, files in os.walk(folder, onerror=unreadable):
        for name in (*names, *files):
            path = Path(directory, name)
            relative = path.relative_to(folder).as_posix()
            mode = path.lstat().st_mode
            if stat.S_ISREG(mode):
                found.append(relative)
            elif not stat.S_ISDIR(mode):
                raise InputError(f"neither a file nor a folder: {relative}")
    if not 1 <= len(found) <= MAX_FILES:
        raise InputError(f"a publication has 1 to {MAX_FILES} files, this folder has {len(found)}")
    return sorted(found)


def prepare(
    folder: Path,
    workspace: str,
    root: str,
    *,
    versions: Mapping[str, str] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """The `begin` payload. An item's id follows from its path, so it is the same next time."""
    versions = dict(versions or {})
    entries = []
    for path in inventory(folder):
        length, digest = _digest(folder / path)
        entry: dict[str, Any] = {
            "item_id": "i" + hashlib.sha256(path.encode()).hexdigest()[:24],
            "relative_path": path,
            "byte_length": length,
            "sha256": digest,
            "intent": "create",
        }
        if path in versions:
            entry |= {"intent": "replace", "expected_version": versions.pop(path)}
        entries.append(entry)
    if versions:
        raise InputError(f"a version for what is not in the folder: {sorted(versions)[0]}")
    stamp = int(time.time() if now is None else now)
    return {
        "workspace_id": workspace,
        "destination_root": root,
        "schema_version": 1,
        "request_key": f"fpk1_{stamp:010d}_{secrets.token_hex(16)}",
        "entries": entries,
    }


def manifest_sha256(request: Mapping[str, Any]) -> str:
    """The digest the server must answer for this request (RFC 8785, entries by item id)."""
    document = {name: request[name] for name in _REQUEST_FIELDS}
    document["entries"] = sorted(request["entries"], key=lambda entry: str(entry["item_id"]))
    said = json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(said.encode()).hexdigest()


def _items(pages: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [row for page in pages for row in page["rows"] if row["row"] == "item"]


def stage_calls(
    folder: Path,
    request: Mapping[str, Any],
    publication_id: str,
    pages: Sequence[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
    """The `stage` payloads for what is not staged yet; their issuance ids are new."""
    rows = {row["item_id"]: row for row in _items(pages)}
    calls: list[list[dict[str, Any]]] = [[]]
    room = STAGE_TEXT_BYTES
    for entry in request["entries"]:
        row = rows.get(entry["item_id"], {"state": "declared", "generation": 0})
        if row["state"] not in {"declared", "receiving"}:
            continue
        item: dict[str, Any] = {
            "item_id": entry["item_id"],
            "issuance_id": secrets.token_hex(16),
            "expected_generation": row["generation"],
        }
        size, text = entry["byte_length"], None
        if size <= STAGE_TEXT_BYTES:
            try:
                text = _read(folder / entry["relative_path"]).decode()
            except UnicodeDecodeError:
                text = None
        if text is None:
            item["request_ticket"], size = True, 0
        else:
            item["text"] = text
        if len(calls[-1]) == STAGE_ITEMS or size > room:
            calls.append([])
            room = STAGE_TEXT_BYTES
        room -= size
        calls[-1].append(item)
    named = {"publication_id": publication_id, "manifest_sha256": manifest_sha256(request)}
    return [{**named, "items": items} for items in calls if items]


def _files_client() -> ModuleType:
    """`my_pa_files.py` beside this file, however this one was started."""
    path = Path(__file__).resolve().with_name("my_pa_files.py")
    spec = importlib.util.spec_from_file_location("my_pa_files", path)
    if spec is None or spec.loader is None:
        raise InputError("my_pa_files.py is not beside this script")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def upload_all(
    folder: Path, request: Mapping[str, Any], answers: Sequence[Mapping[str, Any]], origin: str
) -> dict[str, str]:
    """Send every file that got a ticket; how each ended, by item id."""
    client = _files_client()
    paths = {entry["item_id"]: entry["relative_path"] for entry in request["entries"]}
    ended: dict[str, str] = {}
    for result in (each for answer in answers for each in answer["results"]):
        ticket = result.get("ticket")
        if ticket is None:
            continue
        try:
            target = client.Target(origin, ticket["url"], client.UPLOADS_PREFIX, 60.0)
            with _opened(folder / paths[result["item_id"]]) as handle:
                done = client.upload_handle(handle, target, ticket["token"])
            ended[result["item_id"]] = str(done.get("disposition", "unknown"))
        except (OSError, InputError):
            ended[result["item_id"]] = "the local file is not one that can be read"
        except client.ClientError as error:
            ended[result["item_id"]] = str(error)
    return ended


def check(
    request: Mapping[str, Any], pages: Sequence[Mapping[str, Any]], copies: Path | None = None
) -> dict[str, Any]:
    """What the pages prove about the request; `problems` is empty when that is everything."""
    if not pages or pages[-1]["next_cursor"] is not None:
        raise InputError("the last status page is missing")
    if len({(page["publication_id"], page["revision"], page["state"]) for page in pages}) != 1:
        raise InputError("the pages are not of one moment: read them again from the first")
    if pages[0]["manifest_sha256"] != manifest_sha256(request):
        raise InputError("the pages are of another request")
    rows = _items(pages)
    seen = Counter(row["item_id"] for row in rows)
    declared = {entry["item_id"]: entry for entry in request["entries"]}
    problems = [
        {"item_id": item, "problem": "not declared, or listed more than once"}
        for item, count in sorted(seen.items())
        if item not in declared or count != 1
    ]
    by_id = {row["item_id"]: row for row in rows}
    root = request["destination_root"]
    for item, entry in declared.items():
        row, path = by_id.get(item), entry["relative_path"]
        if row is None:
            problem = "missing from the pages"
        elif row["state"] != "verified":
            problem = row["state"] + (f": {row['reason']}" if row["reason"] else "")
        else:
            receipt = row["receipt"]
            said = (receipt["path"], receipt["byte_length"], receipt["sha256"])
            full = f"{root}/{path}" if root else path
            if said != (full, entry["byte_length"], entry["sha256"]):
                problem = "the receipt is not of the declared file"
            elif copies is None:
                continue
            else:
                try:
                    if _digest(copies / path) == (entry["byte_length"], entry["sha256"]):
                        continue
                    problem = "the bytes read back are not the declared ones"
                except (OSError, InputError):
                    problem = "no copy to compare"
        problems.append({"item_id": item, "relative_path": path, "problem": problem})
    return {
        "publication_id": pages[0]["publication_id"],
        "state": pages[0]["state"],
        "files": len(declared),
        "verified": len(declared) - len({each["item_id"] for each in problems} & set(declared)),
        "attested_by": "service" if copies is None else "bytes read back",
        "problems": problems,
    }


def _json(path: Path | None) -> Any:  # noqa: ANN401 - whatever the file says
    try:
        return json.loads(sys.stdin.read() if path is None else path.read_text("utf-8"))
    except (OSError, ValueError):
        raise InputError("an input is missing or is not JSON") from None


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="my_pa_publish.py", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("prepare", "stage", "upload", "check"):
        command = commands.add_parser(name, allow_abbrev=False)
        if name != "check":
            command.add_argument("folder", type=Path)
        if name != "prepare":
            command.add_argument("--request", type=Path, required=True)
        if name == "prepare":
            command.add_argument("--workspace", required=True)
            command.add_argument("--root", default="")
            command.add_argument("--versions", type=Path)
        elif name == "stage":
            command.add_argument("--publication", required=True)
            command.add_argument("--pages", type=Path)
        elif name == "upload":
            command.add_argument("--origin", required=True)
        else:
            command.add_argument("--bytes", type=Path, dest="copies")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    ended = EXIT_OK
    said: Any
    try:
        if args.command == "prepare":
            versions = None if args.versions is None else _json(args.versions)
            said = prepare(args.folder, args.workspace, args.root, versions=versions)
        elif args.command == "stage":
            if _PUBLICATION.fullmatch(args.publication) is None:
                raise InputError("--publication is not a publication id")
            pages = [] if args.pages is None else _json(args.pages)
            said = stage_calls(args.folder, _json(args.request), args.publication, pages)
        elif args.command == "upload":
            said = upload_all(args.folder, _json(args.request), _json(None), args.origin)
            if set(said.values()) - {"STAGED"}:
                ended = EXIT_UNPROVEN
        else:
            said = check(_json(args.request), _json(None), args.copies)
            if said["problems"]:
                ended = EXIT_UNPROVEN
    except (InputError, OSError) as error:
        said = str(error) if isinstance(error, InputError) else type(error).__name__
        print(f"my_pa_publish: {said}", file=sys.stderr)
        return EXIT_INPUT
    except (KeyError, TypeError, AttributeError):
        print("my_pa_publish: an input does not have the contract's shape", file=sys.stderr)
        return EXIT_INPUT
    print(json.dumps(said, ensure_ascii=False, indent=2))
    return ended


if __name__ == "__main__":
    raise SystemExit(main())

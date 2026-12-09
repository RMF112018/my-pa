"""A fake `rmapi` executable for the WP-RMNB tests: never the real reMarkable cloud.

It answers as rmapi v0.0.35 was observed to answer (coordinator, 2026-12-05):

* `stat` on an existing entry prints a JSON object (`ID`, `Name`, `Version`,
  `ModifiedClient`, ...) on stdout and exits 0;
* `stat` on a missing entry, or one in a missing folder, prints
  `Error:  file doesn't exist` (two spaces) on stderr and exits 1;
* `get <path>` writes `<name>.rmdoc` (a zip) into the working directory;
* `geta <path>` writes `<name>-annotations.pdf` (WP-RMNT-1; the PDF set with
  `annotated`);
* `put` replaces (a new `ID` on `--force`; `Version` stays 0, as on the real cloud),
  `mkdir` makes a folder.

Its state lives in `behaviour.json` beside it: the entries that exist (path ->
id and version), the zip members `get` writes, and per-verb overrides (exit
code, stdout, stderr, a sleep, no file). Every call is appended to
`calls.jsonl`.
"""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path
from typing import Any

from my_pa.infrastructure.meeting_notebooks.rmapi import RmapiDelivery

__all__ = ["FakeRmapi"]

_SCRIPT = """#!{python}
import json, os, sys, time, zipfile
from pathlib import Path
here = Path(__file__).parent
state_file = here / "behaviour.json"
behaviour = json.loads(state_file.read_text())
args = sys.argv[1:]
record = {{"args": args, "env": dict(os.environ), "cwd": os.getcwd()}}
if args and args[0] == "put":
    record["uploaded"] = Path(args[-2]).read_bytes().decode("latin-1")
    record["uploaded_name"] = Path(args[-2]).name
    record["mode"] = oct(Path(args[-2]).stat().st_mode & 0o777)
with (here / "calls.jsonl").open("a") as calls:
    calls.write(json.dumps(record) + "\\n")
verb = args[0] if args else ""
answer = behaviour.get("answers", {{}}).get(verb, {{}})
time.sleep(answer.get("sleep", 0))
if "code" in answer:
    sys.stdout.write(answer.get("stdout", ""))
    sys.stderr.write(answer.get("stderr", ""))
    sys.exit(answer["code"])
entries = behaviour.setdefault("entries", {{}})
def save():
    state_file.write_text(json.dumps(behaviour))
if verb == "stat":
    entry = entries.get(args[1])
    if entry is None:
        sys.stderr.write("Error:  file doesn't exist\\n")
        sys.exit(1)
    # The exact shape rmapi v0.0.35 printed against the real cloud (2026-12-05).
    answer = {{"ID": entry["id"], "Name": args[1].rsplit("/", 1)[-1],
              "Version": entry["version"], "ModifiedClient": entry.get("modified"),
              "Type": entry.get("type", "DocumentType"), "CurrentPage": 0,
              "Starred": False, "Parent": "", "Tags": entry.get("tags", [])}}
    if answer["ModifiedClient"] is None:
        del answer["ModifiedClient"]
    print(json.dumps(answer))
    sys.exit(0)
if verb == "mkdir":
    entries[args[1]] = {{"id": "folder-" + str(len(entries)), "version": 0,
                        "type": "CollectionType", "modified": "2026-12-05T15:00:00Z"}}
    save()
    sys.exit(0)
if verb == "put":
    name = Path(args[-2]).stem
    path = args[-1].rstrip("/") + "/" + name
    behaviour["puts"] = behaviour.get("puts", 0) + 1
    # The real cloud keeps Version 0 across tablet edits and replaces.
    entries[path] = {{"id": "doc-" + str(behaviour["puts"]), "version": 0,
                     "modified": "2026-12-05T15:47:44Z"}}
    save()
    sys.exit(0)
if verb == "geta":
    if answer.get("no_file"):
        sys.exit(0)
    # WP-RMNT-1: the annotations PDF set for that path (rmapi names it
    # `<name>-annotations.pdf`), after any configured state change.
    import base64
    pdf = behaviour.get("annotations", {{}}).get(args[1])
    if pdf is None:
        sys.stderr.write("Error:  file doesn't exist\\n")
        sys.exit(1)
    Path(args[1].rsplit("/", 1)[-1] + "-annotations.pdf").write_bytes(base64.b64decode(pdf))
    if behaviour.get("bump_after_geta"):
        entry = entries.get(args[1])
        if entry is not None:
            entry["modified"] = "2026-12-09T09:59:59Z"
            save()
    sys.exit(0)
if verb == "get":
    if answer.get("no_file"):
        sys.exit(0)
    archive = behaviour.get("archives", {{}}).get(args[1])
    if archive is not None:
        # WP-RMNT-1: a whole synthetic `.rmdoc` set for that path.
        import base64
        Path(args[1].rsplit("/", 1)[-1] + ".rmdoc").write_bytes(base64.b64decode(archive))
        sys.exit(0)
    members = behaviour.get("members", ["doc.content", "doc.metadata", "doc.pdf"])
    with zipfile.ZipFile(Path(args[1].rsplit("/", 1)[-1] + ".rmdoc"), "w") as archive:
        for member in members:
            archive.writestr(member, b"x")
    sys.exit(0)
sys.exit(2)
"""


class FakeRmapi:
    """The fake binary in `root`, and helpers to set its state and read its calls."""

    def __init__(
        self, root: Path, *, folders: tuple[str, ...] = ("/TBR", "/TBR/TBR Meetings")
    ) -> None:
        self.root = root
        self.binary = root / "rmapi"
        self.binary.write_text(_SCRIPT.format(python=sys.executable))
        self.binary.chmod(0o755)
        self.state: dict[str, Any] = {
            "entries": {
                folder: {
                    "id": f"folder-{n}",
                    "version": 0,
                    "type": "CollectionType",
                    "modified": "2026-12-05T15:00:00Z",
                    "tags": ["STAFF MEETING"],
                }
                for n, folder in enumerate(folders)
            }
        }
        self.save()

    def save(self) -> None:
        (self.root / "behaviour.json").write_text(json.dumps(self.state))

    def load(self) -> dict[str, Any]:
        self.state = json.loads((self.root / "behaviour.json").read_text())
        return self.state

    def document(
        self,
        path: str,
        *,
        id_: str = "doc-x",
        version: int = 0,
        modified: str | None = "2026-12-05T15:47:44Z",
    ) -> None:
        self.load()
        self.state["entries"][path] = {"id": id_, "version": version, "modified": modified}
        self.save()

    def answer(self, verb: str, **answer: Any) -> None:  # noqa: ANN401
        self.load()
        self.state.setdefault("answers", {})[verb] = answer
        self.save()

    def members(self, *names: str) -> None:
        self.load()
        self.state["members"] = list(names)
        self.save()

    def archive(self, path: str, rmdoc: bytes) -> None:
        """WP-RMNT-1: what `get <path>` writes."""
        self.load()
        self.state.setdefault("archives", {})[path] = base64.b64encode(rmdoc).decode("ascii")
        self.save()

    def annotated(self, path: str, pdf: bytes) -> None:
        """WP-RMNT-1: what `geta <path>` writes."""
        self.load()
        self.state.setdefault("annotations", {})[path] = base64.b64encode(pdf).decode("ascii")
        self.save()

    def bump_after_geta(self) -> None:
        """WP-RMNT-1: `geta` moves the document's `ModifiedClient` (a sync mid-pull)."""
        self.load()
        self.state["bump_after_geta"] = True
        self.save()

    def calls(self) -> list[dict[str, Any]]:
        path = self.root / "calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]

    def verbs(self) -> list[str]:
        return [call["args"][0] for call in self.calls()]

    def delivery(self, *, timeout: float = 20) -> RmapiDelivery:
        return RmapiDelivery(
            config_path=self.root / "rmapi.conf",
            binary=str(self.binary),
            timeout_seconds=timeout,
            cache_root=self.root / "cache",
        )

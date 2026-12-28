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
* WP-RMNT-2: `put --content-only <name>.pdf <folder>` swaps the PDF of the
  document there and keeps its `.content` page ids and `.rm` files (a page is
  added for each new PDF page, an un-inked page past the PDF's end dropped);
  `rename_pages_on_content_only` makes it regenerate every page id instead,
  the unverified real-cloud behaviour RMNT-2 must fail safe on, and
  `drop_rm_on_content_only` loses one `.rm` (a stroke gone), and
  `swap_rm_on_content_only` swaps two pages' `.rm` (the same strokes, moved).
  `keep_content_on_content_only` swaps the PDF and leaves `.content` as it
  was (WP-RMNT-2b: the cloud before the tablet has synced the new pages).
  `put_document_lands_then_fails` uploads the `.rmdoc` and still exits 1 (a
  timeout after the upload completed). `put
  <name>.rmdoc <folder>` uploads a document under a free name (refused when
  taken, as rmapi does without `--force`); `mv <path> <folder>` moves an entry
  (its source unescaped as rmapi's glob would).
* Daily report notebooks: `ls <folder>` prints `[d]\\tname` or `[f]\\tname` for each entry
  directly in it, and once more for each path in `twice`. With `keep_uploads` a plain
  `put` keeps its PDF in an archive `get` returns, refuses a taken name and a missing
  folder as rmapi does, and `put_lands_then_fails` / `put_fails` exit 1 after or
  before the upload.
* **The ink guard**: `put --force` onto a path whose current document holds any
  `.rm` exits 97 and records the path under `violations` -- a test fails if
  a write ever reaches for `--force` over handwriting.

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
if args and args[0] == "put" and not args[-2].endswith(".rmdoc"):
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
if verb == "ls":
    folder = args[1].rstrip("/")
    if folder and folder not in entries:
        sys.stderr.write("Error:  file doesn't exist\\n")
        sys.exit(1)
    for path in [*entries, *behaviour.get("twice", [])]:
        if path.rpartition("/")[0] == folder:
            kind = "d" if entries[path].get("type") == "CollectionType" else "f"
            print("[" + kind + "]\\t" + path.rpartition("/")[2])
    sys.exit(0)
if verb == "mkdir":
    entries[args[1]] = {{"id": "folder-" + str(len(entries)), "version": 0,
                        "type": "CollectionType", "modified": "2026-12-05T15:00:00Z"}}
    save()
    sys.exit(0)
import base64, io
archives = behaviour.setdefault("archives", {{}})
def stamp():
    behaviour["stamps"] = behaviour.get("stamps", 0) + 1
    # Before the write tests' clock (2026-09-15 13:30): an upload leaves the
    # notebook quiet for the next run.
    return "2026-09-15T10:%02d:%02dZ" % divmod(behaviour["stamps"], 60)
def has_rm(encoded):
    with zipfile.ZipFile(io.BytesIO(base64.b64decode(encoded))) as opened:
        return any(name.endswith(".rm") for name in opened.namelist())
def content_only(encoded, pdf, rename, drop_rm=False, swap_rm=False, keep=False):
    import pypdfium2
    with zipfile.ZipFile(io.BytesIO(base64.b64decode(encoded))) as opened:
        members = {{name: opened.read(name) for name in opened.namelist()}}
    doc = [n for n in members if "/" not in n and n.endswith(".content")][0][:-8]
    members[doc + ".pdf"] = pdf
    document = pypdfium2.PdfDocument(pdf)
    count = len(document)
    document.close()
    content = json.loads(members[doc + ".content"])
    def fresh():
        behaviour["ids"] = behaviour.get("ids", 0) + 1
        return "cc%06d-0000-4000-8000-%012d" % (behaviour["ids"], behaviour["ids"])
    if content.get("formatVersion") == 2:
        kept, used = [], set()
        for page in content["cPages"]["pages"]:
            redir = page["redir"]["value"] if "redir" in page else None
            inked = (doc + "/" + page["id"] + ".rm") in members
            if redir is not None and redir >= count and not inked:
                continue
            if redir is not None:
                used.add(redir)
            kept.append(page)
        for index in range(count):
            if index not in used:
                order = {{"timestamp": "1:9", "value": "z%04d" % index}}
                redir = {{"timestamp": "1:9", "value": index}}
                kept.append({{"id": fresh(), "idx": order, "redir": redir}})
        content["cPages"]["pages"] = kept
        ids = [page["id"] for page in kept]
    else:
        pairs = [(i, r) for i, r in zip(content["pages"], content["redirectionPageMap"])
                 if not (r >= count and (doc + "/" + i + ".rm") not in members)]
        used = {{r for _, r in pairs}}
        pairs += [(fresh(), index) for index in range(count) if index not in used]
        content["pages"] = [i for i, _ in pairs]
        content["redirectionPageMap"] = [r for _, r in pairs]
        ids = list(content["pages"])
    if rename:
        mapping = {{old: fresh() for old in ids}}
        if content.get("formatVersion") == 2:
            for page in content["cPages"]["pages"]:
                page["id"] = mapping[page["id"]]
        else:
            content["pages"] = [mapping[i] for i in content["pages"]]
        for old, new in mapping.items():
            member = doc + "/" + old + ".rm"
            if member in members:
                members[doc + "/" + new + ".rm"] = members.pop(member)
    if swap_rm:
        first, second = sorted(n for n in members if n.endswith(".rm"))[:2]
        members[first], members[second] = members[second], members[first]
    if drop_rm:
        lost = sorted(n for n in members if n.endswith(".rm"))[:1]
        for name in lost:
            del members[name]
    if not keep:
        members[doc + ".content"] = json.dumps(content).encode()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as out:
        for name, data in members.items():
            out.writestr(name, data)
    return base64.b64encode(buffer.getvalue()).decode("ascii")
if verb == "mv":
    source = args[1].replace("\\\\[", "[").replace("\\\\]", "]")
    target = args[2].rstrip("/")
    if source not in entries or entries.get(target, {{}}).get("type") != "CollectionType":
        sys.stderr.write("Error:  file doesn't exist\\n")
        sys.exit(1)
    moved = target + "/" + source.rsplit("/", 1)[-1]
    if moved in entries:
        sys.stderr.write("Error:  entry already exists\\n")
        sys.exit(1)
    entries[moved] = entries.pop(source)
    if source in archives:
        archives[moved] = archives.pop(source)
    save()
    sys.exit(0)
if verb == "put":
    local = Path(args[-2])
    flags = args[1:-2]
    name = local.stem
    path = args[-1].rstrip("/") + "/" + name
    if "--force" in flags and path in archives and has_rm(archives[path]):
        behaviour.setdefault("violations", []).append(path)
        save()
        sys.stderr.write("VIOLATION: put --force over handwriting\\n")
        sys.exit(97)
    if "--content-only" in flags:
        if path not in entries or path not in archives:
            sys.stderr.write("Error:  file doesn't exist\\n")
            sys.exit(1)
        archives[path] = content_only(
            archives[path], local.read_bytes(), behaviour.get("rename_pages_on_content_only"),
            behaviour.get("drop_rm_on_content_only"),
            behaviour.get("swap_rm_on_content_only"),
            behaviour.get("keep_content_on_content_only"),
        )
        entries[path]["modified"] = stamp()
        save()
        sys.exit(0)
    if local.suffix == ".rmdoc":
        if path in entries:
            sys.stderr.write("Error:  entry already exists\\n")
            sys.exit(1)
        if behaviour.get("fail_put_document"):
            sys.stderr.write("Error:  upload failed\\n")
            sys.exit(1)
        data = local.read_bytes()
        with zipfile.ZipFile(io.BytesIO(data)) as opened:
            doc = [n for n in opened.namelist() if "/" not in n and n.endswith(".content")][0][:-8]
        archives[path] = base64.b64encode(data).decode("ascii")
        entries[path] = {{"id": doc, "version": 0, "modified": stamp()}}
        save()
        if behaviour.get("put_document_lands_then_fails"):
            sys.stderr.write("Error:  timeout\\n")
            sys.exit(1)
        sys.exit(0)
    if behaviour.get("keep_uploads"):
        if args[-1].rstrip("/") not in entries:
            sys.stderr.write("Error:  directory doesn't exist\\n")
            sys.exit(1)
        if path in entries and "--force" not in flags:
            sys.stderr.write("Error:  entry already exists (use --force to recreate)\\n")
            sys.exit(1)
        if behaviour.get("put_fails"):
            sys.stderr.write("Error:  failed to upload file\\n")
            sys.exit(1)
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as made:
            made.writestr("doc.content", b"{{}}")
            made.writestr("doc.pdf", local.read_bytes())
        archives[path] = base64.b64encode(buffer.getvalue()).decode("ascii")
    behaviour["puts"] = behaviour.get("puts", 0) + 1
    # The real cloud keeps Version 0 across tablet edits and replaces.
    entries[path] = {{"id": "doc-" + str(behaviour["puts"]), "version": 0,
                     "modified": "2026-12-05T15:47:44Z"}}
    save()
    if behaviour.get("put_lands_then_fails"):
        sys.stderr.write("Error:  timeout\\n")
        sys.exit(1)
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

    def flag(self, name: str, value: object = True) -> None:
        """WP-RMNT-2: set a behaviour switch (`rename_pages_on_content_only`, ...)."""
        self.load()
        self.state[name] = value
        self.save()

    def stored_archive(self, path: str) -> bytes:
        """WP-RMNT-2: the `.rmdoc` the fake holds for `path` now."""
        return base64.b64decode(self.load()["archives"][path])

    def violations(self) -> list[str]:
        return list(self.load().get("violations", []))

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

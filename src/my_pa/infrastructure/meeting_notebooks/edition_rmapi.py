"""The installed rmapi adapter as an edition's create-only provider.

`bootstrap.prep_notebooks` composes it behind `MY_PA_NOTEBOOK_EDITIONS_ENABLED`, off by default.

`EditionRmapi` adds three calls to the worker's `RmapiDelivery` (its process handling,
timeouts and closed codes are used as they are): upload without `--force`, look, and read
back. It has no call that replaces, deletes, moves or renames, and never makes a folder.

What it can and cannot show:

* The client refuses a taken name from its own copy of the tree. **The server is not asked**,
  so another writer in the same moment can leave two documents of one name. That is found
  afterwards, never prevented (the owner's upload rule of 2026-12-30: never replace, find and
  report a duplicate). Ours is confirmed by its id beside the other one; `twins` counts the rest.
* `find` lists the folder and counts. It never takes the first match, as `stat` does. Several of
  which none is known to be ours are never confirmed.
* The content is read by document id. The client keeps, for every document, the digest of its
  whole content (`tree.cache`). The digest must be the same before and after the read, so the
  bytes belong to one version of one document. The cloud's own `Version` stays 0 and is no use.
* **Ours or a twin (R02A-QA-01).** The client's "OK" names no document, and it can say OK after
  ten refused writes with nothing stored (`api/sync15/apictx.go:214-262`). So the id is not
  looked for afterwards: it is **chosen here before the client starts**. The client keeps the id
  of an `.rmdoc` archive (`archive/blob.go:52-60`, `Unpack`), so each attempt sends its PDF in an
  archive with a new random id. An attempt record with that id, the edition, the path, the folder
  id and the digest is on disk before the first byte can leave. A path has one attempt.
  It is free again only when the client refused before any upload or never started, or when the
  record could not be written. The records need a **lasting folder of their own** (`attempts`),
  not the client's cache. It must exist: it is never made here, so a volume that is not there
  stops the sending. Without its record an edition is never confirmed.
  Another document with the same name and the same bytes has another id and never counts.
* **The records' folder is proven at every use** (`_Store`). A volume that is not mounted leaves
  an empty folder, or another one, at the same path. So the folder holds a marker with the id
  that the composition expects (`store_id`), written once by `make_attempt_store`, by hand. It
  is opened once per use, and the marker is read and the record written through that one
  handle, so both are of the same volume. It must be this user's own and closed to others.
  If any of this fails nothing is sent; after a sending the edition stays uncertain.
* **The attempt is in the database as well** (`mirror`), and there first. A volume that was lost
  and made anew is empty; the path is taken all the same, so nothing is sent a second time.
* **Three facts are needed**: the record, the client's OK for that attempt, and this very id read
  back from the cloud with our bytes. The version first seen is noted in the record, but not
  compared later, because handwriting changes it. Without the OK (a
  lost answer, a crash) the edition is `identity_unproven`, although its id may be there: that is
  the coordinator's rule of 2026-12-27, which costs that Meeting its updates.
* `admitted` is False unless the upload rule is set (`MY_PA_NOTEBOOK_EDITIONS_UPLOAD_RULE`).
  Then `create` refuses before anything is recorded or sent. Looks are still made: they only read.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
import unicodedata
import uuid
import zipfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Protocol, TextIO

from my_pa.contracts.ports import NotCreatedError, NotebookDeliveryError, RemoteDocument
from my_pa.infrastructure.meeting_notebooks.rmapi import (
    RmapiDelivery,
    _checked_folder,
    _checked_name,
    _hidden,
    _only_file,
    classify,
    redact,
)

__all__ = ["Attempt", "AttemptMirror", "EditionRmapi", "Entry", "attempt_store_fault",
           "make_attempt_store"]  # fmt: skip

_TAKEN = "entry already exists"
_NO_FOLDER = "directory doesn't exist"
#: Printed before the first byte is sent (`shell/put.go`), and never with a refusal.
_STARTED = "uploading: ["


@dataclass(frozen=True, slots=True)
class Entry:
    document_id: str
    version: int
    modified: str
    kind: str
    name: str
    #: The digest of everything the document consists of, from the client's own tree.
    whole: str


@dataclass(frozen=True, slots=True)
class Attempt:
    """The one upload that was ever begun for a path. Written before it begins."""

    path: str
    folder_id: str
    #: The ledger's edition, which stands for one Meeting, phase and prep.
    edition: str
    #: Chosen for this attempt alone; the document the client creates has it.
    document_id: str
    pdf_sha256: str
    acknowledged: bool = False
    #: The digest of the whole document when it was first read back as ours.
    bound: str | None = None


class AttemptMirror(Protocol):
    """The attempts in the database. Each call raises `OSError` when it was not stored."""

    def begin(self, attempt: Attempt) -> None:
        """`FileExistsError` when the path has had an attempt."""
        ...

    def acknowledge(self, attempt: Attempt) -> None: ...

    def forget(self, path: str) -> None: ...


class EditionRmapi(RmapiDelivery):
    """`CreateOnlyProvider`. `folder` is the one folder for editions, `folder_id` its id.

    `owner` is the ledger's `path_owner`: the edition that has a path. `attempts` is the
    lasting folder for the attempt records, outside the client's cache.
    """

    def __init__(
        self,
        *,
        folder: str,
        folder_id: str,
        owner: Callable[[str], str | None],
        attempts: Path,
        store_id: str,
        admitted: bool = False,
        mirror: AttemptMirror | None = None,
        **delivery: Any,  # noqa: ANN401 - as `RmapiDelivery` takes them
    ) -> None:
        super().__init__(**delivery)
        self._folder, self._folder_id = _checked_folder(folder), folder_id
        self._owner, self._admitted, self._mirror = owner, admitted, mirror
        self._seen: dict[str, Entry] = {}
        self._twins: dict[str, int] = {}
        self._attempts = attempts.resolve()
        if not attempts.is_absolute() or self._attempts.is_relative_to(self._cache.resolve()):
            raise ValueError("the attempt records need a lasting folder outside the cache")
        if not self._attempts.is_dir():
            raise ValueError("the folder for the attempt records does not exist")
        if not store_id:
            raise ValueError("the attempt records' folder needs a known id")
        self._store_id = store_id

    @property
    def admitted(self) -> bool:
        return self._admitted

    def create(self, folder: str, name: str, pdf: bytes, *, seconds: float) -> None:
        if not self._admitted:  # the service asks too; this holds for any other caller
            raise NotCreatedError("upload_rule_not_set")
        if folder != self._folder:
            raise NotCreatedError("folder_not_reserved")
        try:
            _checked_name(name)
        except NotebookDeliveryError as error:
            raise NotCreatedError(error.code) from None
        path = f"{folder}/{name}"
        try:
            edition = self._owner(path)
        except Exception:
            raise NotCreatedError("edition_unreadable") from None
        if edition is None:
            raise NotCreatedError("no_edition")
        attempt = Attempt(
            path, self._folder_id, edition, str(uuid.uuid4()), hashlib.sha256(pdf).hexdigest()
        )
        with tempfile.TemporaryDirectory(prefix="my-pa-notebook-") as work:
            local = Path(work) / f"{name}.rmdoc"
            try:
                _write_archive(local, attempt.document_id, pdf)
                self._begin(attempt)
            except FileExistsError:  # an earlier attempt may have created it: never a second one
                raise NotebookDeliveryError("already_attempted") from None
            except OSError:
                raise NotCreatedError("attempt_not_recorded") from None
            try:
                done = self.with_time_left(seconds)._run(("put", str(local), folder))
            except NotebookDeliveryError as error:
                if error.code != "rmapi_missing":
                    raise
                self._forget(path)  # the client never started
                raise NotCreatedError(error.code) from None
        if done.returncode == 0:
            self._keep(replace(attempt, acknowledged=True))
            if self._mirror is not None:
                with suppress(OSError):  # the record on disk is the one that is read
                    self._mirror.acknowledge(attempt)
            return
        hide = (folder, f"{name}.rmdoc")
        # The client refuses before it says that it uploads (`shell/put.go:186-230`). A title can
        # repeat its words, so a refusal counts only when no upload was announced.
        said = _hidden(" ".join(done.output.split()), hide)
        refused = done.returncode == 1 and _STARTED not in done.output
        if refused and (_TAKEN in said or _NO_FOLDER in said):
            self._forget(path)
            raise NotCreatedError("name_taken" if _TAKEN in said else "folder_missing")
        raise NotebookDeliveryError(
            classify(done.output, hide=hide), redact(done.output, hide=hide)
        )

    def find(self, path: str) -> RemoteDocument | None:
        self._seen.pop(path, None)
        self._twins.pop(path, None)
        found = self._named(path)
        if not found:
            return None
        ours = self._attempt(path)
        # Of documents of which none is known by its id, one may be ours.
        others = [e for e in found if ours is not None and e.document_id != ours.document_id]
        self._twins[path] = len(found) - 1 if ours is None else len(others)
        one = self._ours_or_only(path, found)
        if one is None:
            return RemoteDocument("ambiguous", 0, None)  # taken; `content_sha256` refuses it
        self._seen[path] = one
        return RemoteDocument(one.document_id, one.version, one.modified)

    def twins(self, path: str) -> int:
        return self._twins.get(path, 0)

    def content_sha256(self, path: str) -> str:
        before = self._the_one(path)
        if before != self._seen.get(path):
            raise NotebookDeliveryError("identity_changed")
        ours = self._attempt(path)
        if ours is None or not ours.acknowledged:
            raise NotebookDeliveryError("identity_unproven")
        if ours.document_id != before.document_id:
            raise NotebookDeliveryError("identity_is_another")
        with tempfile.TemporaryDirectory(prefix="my-pa-rmapi-get-") as work:
            self._checked_call(("get", "--id", before.document_id), cwd=Path(work), targets=(path,))
            archive = Path(work) / "read.rmdoc"
            archive.write_bytes(_only_file(Path(work), (".rmdoc", ".zip"), "download_unreadable"))
            digest = _pdf_digest(archive, before.document_id)
        if self._the_one(path) != before:
            raise NotebookDeliveryError("identity_changed")
        if ours.bound is None and digest == ours.pdf_sha256:
            self._keep(replace(ours, bound=before.whole))
        return digest

    # ---- internals -------------------------------------------------------------

    @staticmethod
    def _file(path: str) -> str:
        return f"{hashlib.sha256(path.encode()).hexdigest()}.json"

    @contextmanager
    def _store(self) -> Iterator[int]:
        """The records' folder, open and proven to be the expected one; else `OSError`."""
        folder = os.open(self._attempts, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            seen = os.fstat(folder)
            if seen.st_uid != os.geteuid() or stat.S_IMODE(seen.st_mode) != 0o700:
                raise PermissionError("the attempt records are open to others")
            marker = os.open(_MARKER, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=folder)
            with os.fdopen(marker) as file:
                if file.read(200) != self._store_id:
                    raise OSError("another folder is in place of the attempt records")
            yield folder
        finally:
            os.close(folder)

    def _begin(self, attempt: Attempt) -> None:
        """In the database and on disk before the client starts; `FileExistsError` when the path
        had an attempt in either."""
        if self._mirror is not None:
            self._mirror.begin(attempt)
        try:
            self._on_disk(attempt)
        except FileExistsError:
            raise  # what the database has now says the same as the disk: the path is taken
        except OSError:
            if self._mirror is not None:
                self._mirror.forget(attempt.path)
            raise

    def _on_disk(self, attempt: Attempt) -> None:
        name = self._file(attempt.path)
        with self._store() as store, _created(name, store) as file:
            try:
                _flush(file, attempt)
                os.fsync(store)
            except OSError:  # nothing was sent, so the path stays free for a later attempt
                os.unlink(name, dir_fd=store)
                raise

    def _forget(self, path: str) -> None:
        """The path is free again. When that cannot be stored it stays taken: the safe side."""
        try:
            with self._store() as store:
                os.unlink(self._file(path), dir_fd=store)
                os.fsync(store)
            if self._mirror is not None:
                self._mirror.forget(path)
        except OSError:
            return

    def _keep(self, attempt: Attempt) -> None:
        """Replace the record at once and whole. Not kept: the edition stays uncertain."""
        name = self._file(attempt.path)
        part = f"{name}.{uuid.uuid4()}.part"
        try:
            with self._store() as store:
                # Only a record that is there is replaced: this volume saw the attempt begin.
                os.stat(name, dir_fd=store, follow_symlinks=False)
                try:
                    with _created(part, store) as file:
                        _flush(file, attempt)
                    os.replace(part, name, src_dir_fd=store, dst_dir_fd=store)
                except OSError:
                    with suppress(OSError):
                        os.unlink(part, dir_fd=store)
                    raise
                os.fsync(store)
        except OSError:
            raise NotebookDeliveryError("identity_unrecorded") from None

    def _attempt(self, path: str) -> Attempt | None:
        """The attempt for exactly this path, folder and edition, else `None`."""
        try:
            with self._store() as store:
                file = os.open(self._file(path), os.O_RDONLY | os.O_NOFOLLOW, dir_fd=store)
                with os.fdopen(file) as record:
                    row: Any = json.load(record)
            if not isinstance(row["edition"], str) or not isinstance(row["acknowledged"], bool):
                return None
            kept = Attempt(**row)
        except (OSError, ValueError, TypeError, KeyError):
            return None
        scope = (kept.path, kept.folder_id, kept.edition)
        return kept if scope == (path, self._folder_id, self._owner(path)) else None

    def _tree(self) -> list[Any]:
        return json.loads((self._cache / "rmapi" / "tree.cache").read_bytes())["Docs"] or []

    def _the_one(self, path: str) -> Entry:
        found = self._named(path)
        one = self._ours_or_only(path, found)
        if one is None:
            if found and attempt_store_fault(self._attempts, self._store_id) is not None:
                # The volume is away, so nothing says which is ours: not that it is another.
                raise NotebookDeliveryError("identity_unproven")
            raise NotebookDeliveryError("ambiguous_name" if found else "not_there")
        return one

    def _ours_or_only(self, path: str, found: list[Entry]) -> Entry | None:
        """Of several documents with the name the one that our acknowledged attempt made."""
        if len(found) > 1:
            ours = self._attempt(path)
            if ours is None or not ours.acknowledged:
                return None
            found = [entry for entry in found if entry.document_id == ours.document_id]
        return found[0] if len(found) == 1 and found[0].kind == "DocumentType" else None

    def _named(self, path: str) -> list[Entry]:
        folder, _, name = _checked_folder(path).rpartition("/")
        if folder != self._folder:
            raise NotebookDeliveryError("folder_not_reserved")
        wanted = unicodedata.normalize("NFC", name)
        return [e for e in self._list() if unicodedata.normalize("NFC", e.name).strip() == wanted]

    def _list(self) -> list[Entry]:
        """Every entry of the folder, which must be the one whose id was recorded."""
        done = self._run(("-json", "ls", f"{self._folder}/"))
        if done.returncode != 0:
            raise NotebookDeliveryError(
                classify(done.output, hide=(self._folder,)),
                redact(done.output, hide=(self._folder,)),
            )
        try:
            rows = json.loads(done.stdout)
            tree = self._tree()
            whole = {doc["DocumentID"]: doc["Hash"] for doc in tree}
            # The client keeps a document whose description it cannot read, without a name,
            # and lists it nowhere. It could be the one that is looked for.
            if any(not doc["Metadata"]["visibleName"] for doc in tree):
                raise NotebookDeliveryError("listing_incomplete")
            entries = [
                Entry(
                    row["id"],
                    row["version"],
                    row["modifiedClient"],
                    row["type"],
                    row["name"],
                    whole[row["id"]],
                )
                for row in rows
                if row["parent"] == self._folder_id
            ]
        except (OSError, ValueError, KeyError, TypeError):
            raise NotebookDeliveryError("listing_unreadable") from None
        if not rows:  # an empty folder names no parent: ask for the folder itself
            there = self.stat(self._folder)
            if there is None or there.document_id != self._folder_id:
                raise NotebookDeliveryError("folder_changed")
        if len(entries) != len(rows) or any(not e.name or not e.whole for e in entries):
            raise NotebookDeliveryError("listing_incomplete")
        return entries


#: Create, never open what is there.
_NEW = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
#: In the attempt records' folder: its id.
_MARKER = "store-id"


def _flush(file: TextIO, attempt: Attempt) -> None:
    json.dump(asdict(attempt), file)
    file.flush()
    os.fsync(file.fileno())


def _created(name: str, folder: int) -> TextIO:
    return os.fdopen(os.open(name, _NEW, 0o600, dir_fd=folder), "w")


def attempt_store_fault(folder: Path, store_id: str) -> str | None:
    """Why the attempts' folder cannot be used now; `None`: it is the expected one."""
    try:
        seen = folder.lstat()
        if seen.st_uid != os.geteuid() or stat.S_IMODE(seen.st_mode) != 0o700:
            return "attempts_volume_open_to_others"
        same = store_id != "" and (folder / _MARKER).read_text() == store_id
    except (OSError, ValueError):
        return "attempts_volume_missing"
    return None if same else "attempts_volume_is_another"


def make_attempt_store(folder: Path) -> str:
    """Give an empty folder its marker, and return the id to configure. Once, by hand.

    It refuses a folder that holds anything: a store that lost its marker is looked at by a
    person, never taken into use again.
    """
    if any(folder.iterdir()):
        raise ValueError("the folder is not empty")
    store_id = str(uuid.uuid4())
    folder.chmod(0o700)
    handle = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with _created(_MARKER, handle) as file:
            file.write(store_id)
            file.flush()
            os.fsync(file.fileno())
        os.fsync(handle)
    finally:
        os.close(handle)
    return store_id


#: What the client itself writes beside a PDF (`archive/zipdoc.go:182-226`), field by field.
_CONTENT = {
    "dummyDocument": False,
    "extraMetadata": {
        "LastBrushColor": "",
        "LastBrushThicknessScale": "",
        "LastColor": "",
        "LastEraserThicknessScale": "",
        "LastEraserTool": "",
        "LastPen": "Finelinerv2",
        "LastPenColor": "",
        "LastPenThicknessScale": "",
        "LastPencil": "",
        "LastPencilColor": "",
        "LastPencilThicknessScale": "",
        "LastTool": "Finelinerv2",
        "ThicknessScale": "",
        "LastFinelinerv2Size": "1",
    },
    "fileType": "pdf",
    "fontName": "",
    "lastOpenedPage": 0,
    "lineHeight": -1,
    "margins": 180,
    "orientation": "",
    "pageCount": 0,
    "pages": None,
    "pageTags": None,
    "tags": None,
    "redirectionPageMap": None,
    "textScale": 1,
}


def _write_archive(target: Path, document_id: str, pdf: bytes) -> None:
    """The PDF under our id. Without a description the client writes its usual one."""
    content = json.dumps(_CONTENT, separators=(",", ":")).encode()
    with zipfile.ZipFile(target, "w") as archive:
        for suffix, body in (("content", content), ("pdf", pdf)):
            member = zipfile.ZipInfo(f"{document_id}.{suffix}")
            member.external_attr = 0o600 << 16
            archive.writestr(member, body)
    target.chmod(0o600)


def _pdf_digest(archive: Path, document_id: str) -> str:
    try:
        with zipfile.ZipFile(archive) as opened:
            names = opened.namelist()
            pdfs = [name for name in names if name == f"{document_id}.pdf"]
            if len(pdfs) != 1 or any(not name.startswith(document_id) for name in names):
                raise NotebookDeliveryError("identity_changed")
            return hashlib.sha256(opened.read(pdfs[0])).hexdigest()
    except (zipfile.BadZipFile, OSError):
        raise NotebookDeliveryError("download_unreadable") from None

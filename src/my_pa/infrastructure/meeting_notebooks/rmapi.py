"""`NotebookDeliveryPort` over the pinned ddvk/rmapi v0.0.35 binary (WP-RMNB N3).

The image installs `rmapi-linux-amd64.tar.gz` v0.0.35 (SHA-256
`117616151d11937446ead6972b0934f97155443087f8406141db38fd1ac8fb25`, checked at
build time) as `/usr/local/bin/rmapi`. This adapter runs it as a subprocess and
nothing else:

* **Fixed program, fixed verbs.** The binary path is a constant of the
  composition (tests pass a fake script); the only verbs are `stat`, `mkdir`
  `get` and `put --force`, for the notebook reads (WP-RMNT-1) `geta`, and
  for writing back (WP-RMNT-2, below) `put --content-only`, `put` and `mv`.
  `geta` writes `<name>-annotations.pdf`: the document with its handwriting
  drawn by rmapi. Their arguments are a cloud folder and a document name,
  both validated here (absolute, no control character, no `..`, never starting
  with `-`). No URL or host is passed or configurable: the subprocess
  environment is built from scratch, so `RMAPI_HOST`, `RMAPI_AUTH`,
  `RMAPI_DOC` and `RMAPI_TRACE` set on the process can never reach rmapi. Only
  `RMAPI_CONFIG` (the credential file from settings), a private `HOME`, a cache
  directory and a fixed `PATH` are given.
* **Bounded.** Every call has a hard timeout (default 45 s,
  `MY_PA_MEETING_NOTEBOOKS_RMAPI_TIMEOUT_S`); stdin is `/dev/null`, so an
  expired pairing that makes rmapi ask for a one-time code fails at once
  instead of waiting.
* **"Missing" is a positive answer, never an inference.** `stat` returns
  `None` only when rmapi exits 1 saying `file doesn't exist` (the v0.0.35
  wording, verified against the real cloud). Every other failure, an empty
  answer or a JSON entry without an id and version raises, so a transient
  error can never read as "no document, so no ink" and lead to `put --force`
  over handwriting (review round 1, finding 1). The same rule makes folders.
* **Nothing leaks.** stdout and stderr are captured, never logged, and reduced
  to a closed code (`timeout`, `rate_limited`, `auth_refused`, `unreachable`,
  `rmapi_missing`, `rmapi_error`). `rate_limited` (an HTTP 429, "too many
  requests", "rate limit") is checked first: a throttled token renewal is not a
  refused credential (WP-RMNT-2b). The operator CLI may print `detail`, a bounded excerpt with
  every token-like run, URL and e-mail address redacted.
* **Replace in place, never over ink.** `put --force` replaces a document of
  the same name by recreating it, which **deletes any handwriting on it**
  (verified against the real cloud by the operator, 2026-12-05). So
  `has_ink` comes first: it `stat`s the path and, when a document is there,
  `get`s it (an `.rmdoc` zip) into a private directory and reports whether
  the archive holds any `*.rm` page file (one per inked page). The service
  never calls `put` over ink. The delivery never uses `--content-only`: a
  rebuilt PDF would shift the page layout under the ink. The folder is
  created, component by component, only when `stat` says it is missing. `put_new`
  is the same upload without `--force`, for a standup's one notebook: it never
  replaces anything.
* **A daily report's folder is the owner's own.** `list_folder` (rmapi `ls`) names what a
  folder holds, twice when two entries share a name, which `stat` cannot tell; and
  `put_in_folder` uploads a new document without `--force` and without ever
  making the folder.
* **Writing back (WP-RMNT-2)** adds three verbs and still never `--force`:
  `put --content-only <name>.pdf <folder>` replaces the PDF of an existing
  document and keeps its `.content`, page ids and `.rm` files (the
  transcription append only adds pages after every existing one, so no
  stroke moves); `put <name>.rmdoc <folder>` uploads a rebuilt document under
  a name that must be free (rmapi refuses a taken one without `--force`); and
  `mv <path> <folder>`, whose source rmapi globs, so `[` and `]` are escaped
  and a name with `*` or `?` is refused.

The credential file is read and refreshed by rmapi itself (it rewrites the
user token), which is why the NAS mount is read-write; this module never opens
it.
"""

from __future__ import annotations

import copy
import io
import json
import re
import subprocess
import tempfile
import time
import zipfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from my_pa.contracts.ports import (
    NotebookDeliveryError,
    NotebookDeliveryPort,
    NotebookWritePort,
    RemoteDocument,
    ReportNotebookDeliveryPort,
)

__all__ = [
    "DEFAULT_TIMEOUT_SECONDS",
    "RMAPI_BINARY",
    "RmapiDelivery",
    "classify",
    "redact",
]

RMAPI_BINARY: Final = "/usr/local/bin/rmapi"
#: rmapi v0.0.35's answer to `stat` on a missing entry (stderr `Error:  file doesn't
#: exist`, exit 1; verified against the real cloud 2026-12-05). The only "missing".
_NOT_FOUND: Final = "file doesn't exist"
#: The largest downloaded document `has_ink` opens (an `.rmdoc` of a notebook).
MAX_DOCUMENT_BYTES: Final = 200_000_000
DEFAULT_TIMEOUT_SECONDS: Final = 45.0
_PATH: Final = "/usr/local/bin:/usr/bin:/bin"

type Runner = Callable[..., subprocess.CompletedProcess[bytes]]

_AUTH: Final = (
    "401",
    "403",
    "unauthorized",
    "forbidden",
    "one-time code",
    "onetime code",
    "enter one",
    "failed to get user token",
    "failed to renew user token",
    "invalid token",
    "token expired",
    "token is expired",
    "authentication failed",
    "failed to authenticate",
    "authorization failed",
    "not authenticated",
    "re-authenticate",
    "reauthenticate",
)
#: WP-RMNT-2b corrective cycle 1: after the throttling check has failed, any
#: other mention of a token or of authenticating is a refused credential
#: ("unable to authenticate device", "failed to create a new device token",
#: "invalid user token"), so the write steps stop instead of retrying it. The
#: call's own names are hidden first, so a notebook named "token" is not one.
_AUTH_CATCH_ALL: Final = ("token", "authenticat")
#: WP-RMNT-2b: the cloud throttling rmapi (each call renews the user token, so
#: a burst of calls draws a 429). Checked before every other marker: a throttled
#: token renewal ("failed to renew user token: status 429") is `rate_limited`,
#: never `auth_refused`. A bare 429 counts only in HTTP context (after
#: status/code/error/http/failed/token/response, or as "429 too many"), and the
#: call's own names are hidden before matching: a notebook "Room 429 sync" is
#: not a throttle (corrective cycle 1).
_RATE_LIMITED: Final[re.Pattern[str]] = re.compile(
    r"(?:status|code|error|http|failed|token|response)\D{0,3}429\b"
    r"|\b429\s+too many"
    r"|too many requests"
    r"|rate[ -]?limit"
)
_UNREACHABLE: Final = (
    "dial tcp",
    "no such host",
    "connection refused",
    "network is unreachable",
    "i/o timeout",
    "tls handshake",
    "connection reset",
    "temporary failure in name resolution",
    "eof",
)


@dataclass(frozen=True, slots=True)
class _Completed:
    returncode: int
    stdout: str
    output: str


def classify(output: str, *, hide: Sequence[str] = ()) -> str:
    """The closed code of a failed rmapi run, from its own words (never kept).

    `hide`: the call's own cloud paths and names (`redact`), removed before any
    marker is matched, so a name echoed back can never choose the code.
    """
    text = _hidden(" ".join(output.split()), hide).casefold()
    # `findall`, not `search`: this module holds a port reference, and the
    # capability walk reads `.search(...)` on an untyped receiver as a port call.
    if _RATE_LIMITED.findall(text):
        return "rate_limited"
    if any(marker in text for marker in _UNREACHABLE):
        return "unreachable"
    if any(marker in text for marker in _AUTH) or any(marker in text for marker in _AUTH_CATCH_ALL):
        return "auth_refused"
    return "rmapi_error"


_REDACTIONS: Final = (
    (re.compile(r"https?://\S+"), "[url]"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "[email]"),
    (re.compile(r"[A-Za-z0-9_\-.=/+]{20,}"), "[redacted]"),
)


def _hidden(text: str, hide: Sequence[str]) -> str:
    """`text` with each of the call's own cloud paths and names replaced by `[target]`.

    `hide` holds only user-meaningful values: cloud paths, cloud folders and
    document names, never a local temporary path (its fixed components would
    cut tokens apart). Each value, each `/` part of it and its last part
    without a suffix, when three or more characters long, is replaced, longest
    first.
    """
    parts: set[str] = set()
    for value in hide:
        value = " ".join(value.split())
        pieces = value.split("/")
        parts.add(value)
        parts.update(pieces)
        parts.add(pieces[-1].rpartition(".")[0])
    for part in sorted((part for part in parts if len(part) >= 3), key=len, reverse=True):
        text = text.replace(part, "[target]")
    return text


def redact(output: str, *, limit: int = 300, hide: Sequence[str] = ()) -> str:
    """A bounded excerpt of rmapi's output with tokens, URLs and addresses removed.

    The token, URL and address patterns run first, on rmapi's own words; then
    `hide` (WP-RMNT-2b: the call's own cloud paths and names, see `_hidden`)
    becomes `[target]`, so a notebook's name (a Meeting title) never reaches a
    log line through rmapi echoing it. In that order a hidden value can never
    split a token into pieces short enough to survive (corrective cycle 1).
    """
    text = " ".join(output.split())
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return _hidden(text, hide)[:limit]


def _has_control(text: str) -> bool:
    return any(ord(char) < 32 or ord(char) == 127 for char in text)


def _checked_folder(folder: str) -> str:
    if (
        not folder.startswith("/")
        or folder != folder.strip()
        or _has_control(folder)
        or any(part in ("", ".", "..") for part in folder[1:].split("/"))
        or len(folder) > 512
    ):
        raise NotebookDeliveryError("invalid_target")
    return folder


def _checked_name(name: str) -> str:
    if (
        not name
        or name != name.strip()
        or name.startswith(("-", "."))
        or "/" in name
        or _has_control(name)
        or len(name) > 255
    ):
        raise NotebookDeliveryError("invalid_target")
    return name


def _only_file(work: Path, suffixes: tuple[str, ...], code: str) -> bytes:
    """The one file with one of `suffixes` rmapi wrote into `work`, bounded; else `code`."""
    found = [entry for entry in work.iterdir() if entry.is_file() and entry.suffix in suffixes]
    if len(found) != 1 or found[0].stat().st_size > MAX_DOCUMENT_BYTES:
        raise NotebookDeliveryError(code)
    return found[0].read_bytes()


def _glob_escaped(path: str) -> str:
    """`path` for rmapi `mv`, which globs its source: brackets escaped, wildcards refused."""
    if "*" in path or "?" in path or "\\" in path:
        raise NotebookDeliveryError("invalid_target")
    return path.replace("[", "\\[").replace("]", "\\]")


class RmapiDelivery(NotebookDeliveryPort, NotebookWritePort, ReportNotebookDeliveryPort):
    """The reMarkable cloud through rmapi (module docstring)."""

    def __init__(
        self,
        *,
        config_path: Path,
        binary: str = RMAPI_BINARY,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        cache_root: Path | None = None,
        run: Runner = subprocess.run,
    ) -> None:
        if not config_path.is_absolute():
            raise ValueError("the rmapi config path must be absolute")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        self._config = config_path
        self._binary = binary
        self._timeout = timeout_seconds
        self._cache = cache_root or Path(tempfile.gettempdir()) / "my-pa-rmapi-cache"
        self._run_process = run
        #: `time.monotonic()` after which no call runs (`with_time_left`); None: no cap.
        self._deadline: float | None = None

    def with_time_left(self, seconds: float) -> RmapiDelivery:
        bounded = copy.copy(self)
        bounded._deadline = time.monotonic() + seconds
        return bounded

    # ---- the port ---------------------------------------------------------------------

    def stat(self, path: str) -> RemoteDocument | None:
        """The entry, or `None` only on rmapi's own "does not exist" answer (exit 1).

        Anything else that is not a readable JSON entry raises: an HTTP error,
        an empty answer, another exit code, output without an id or version.
        """
        completed = self._run(("stat", _checked_folder(path)))
        if completed.returncode == 1 and _NOT_FOUND in completed.output:
            return None
        if completed.returncode != 0:
            raise NotebookDeliveryError(
                classify(completed.output, hide=(path,)),
                redact(completed.output, hide=(path,)),
            )
        try:
            entry = json.loads(completed.stdout)
        except ValueError:
            raise NotebookDeliveryError("stat_unreadable") from None
        if not isinstance(entry, dict):
            raise NotebookDeliveryError("stat_unreadable")
        document_id, version = entry.get("ID"), entry.get("Version")
        modified = entry.get("ModifiedClient")
        if (
            not isinstance(document_id, str)
            or not document_id
            or isinstance(version, bool)
            or not isinstance(version, int)
        ):
            raise NotebookDeliveryError("stat_unreadable")
        return RemoteDocument(
            document_id=document_id[:128],
            version=version,
            modified_client=modified[:64] if isinstance(modified, str) and modified else None,
        )

    def has_ink(self, path: str) -> bool:
        name = _checked_folder(path).rpartition("/")[2]
        _checked_name(name)
        if self.stat(path) is None:
            return False
        with tempfile.TemporaryDirectory(prefix="my-pa-rmapi-get-") as work:
            self._checked_call(("get", path), cwd=Path(work), targets=(path,))
            archives = [
                entry
                for entry in Path(work).iterdir()
                if entry.is_file() and entry.suffix in (".rmdoc", ".zip")
            ]
            if len(archives) != 1 or archives[0].stat().st_size > MAX_DOCUMENT_BYTES:
                raise NotebookDeliveryError("ink_unknown")
            try:
                with zipfile.ZipFile(archives[0]) as archive:
                    names = archive.namelist()
            except (zipfile.BadZipFile, OSError):
                raise NotebookDeliveryError("ink_unknown") from None
        return any(member.endswith(".rm") for member in names)

    def download(self, path: str) -> bytes:
        """WP-RMNT-1: `get` into a private directory; the one `.rmdoc` it wrote."""
        _checked_name(_checked_folder(path).rpartition("/")[2])
        with tempfile.TemporaryDirectory(prefix="my-pa-rmapi-get-") as work:
            self._checked_call(("get", path), cwd=Path(work), targets=(path,))
            return _only_file(Path(work), (".rmdoc", ".zip"), "download_unreadable")

    def annotations(self, path: str) -> bytes:
        """WP-RMNT-1: `geta` into a private directory; the one PDF it wrote."""
        _checked_name(_checked_folder(path).rpartition("/")[2])
        with tempfile.TemporaryDirectory(prefix="my-pa-rmapi-geta-") as work:
            self._checked_call(("geta", path), cwd=Path(work), targets=(path,))
            return _only_file(Path(work), (".pdf",), "annotations_unreadable")

    def put(self, folder: str, name: str, pdf: bytes) -> str:
        return self._put(folder, name, pdf, "--force")

    def put_new(self, folder: str, name: str, pdf: bytes) -> str:
        """`put` without `--force`: rmapi v0.0.35 refuses a name that is taken."""
        return self._put(folder, name, pdf)

    def list_folder(self, folder: str) -> tuple[tuple[bool, str], ...]:
        """`(is a folder, name)` of every entry in `folder` (`/` is the root)."""
        path = folder if folder == "/" else _checked_folder(folder)
        completed = self._run(("ls", path))
        if completed.returncode != 0:
            raise NotebookDeliveryError(
                classify(completed.output, hide=(path,)), redact(completed.output, hide=(path,))
            )
        rows = [line.partition("\t") for line in completed.stdout.splitlines()]
        return tuple((kind == "[d]", name) for kind, _, name in rows if kind in ("[d]", "[f]"))

    def put_in_folder(self, folder: str, name: str, pdf: bytes) -> str:
        """`put_new` into a folder that must exist: rmapi refuses a missing one."""
        return self._put(folder, name, pdf, make_folder=False)

    def stored_pdf(self, path: str) -> bytes:
        """The one PDF of the downloaded archive: the bytes that were uploaded."""
        try:
            with zipfile.ZipFile(io.BytesIO(self.download(path))) as archive:
                found = [entry for entry in archive.infolist() if entry.filename.endswith(".pdf")]
                if len(found) != 1 or found[0].file_size > MAX_DOCUMENT_BYTES:
                    raise NotebookDeliveryError("download_unreadable")
                return archive.read(found[0])
        except (zipfile.BadZipFile, OSError):
            raise NotebookDeliveryError("download_unreadable") from None

    def _put(
        self, folder: str, name: str, pdf: bytes, *flags: str, make_folder: bool = True
    ) -> str:
        folder = _checked_folder(folder)
        name = _checked_name(name)
        if make_folder:
            self._ensure_folder(folder)
        with tempfile.TemporaryDirectory(prefix="my-pa-notebook-") as work:
            local = Path(work) / f"{name}.pdf"
            local.write_bytes(pdf)
            local.chmod(0o600)
            self._checked_call(("put", *flags, str(local), folder), targets=(folder, f"{name}.pdf"))
        return f"{folder}/{name}"

    # ---- writing back (WP-RMNT-2) ----------------------------------------------------

    def put_content_only(self, folder: str, name: str, pdf: bytes) -> None:
        folder = _checked_folder(folder)
        name = _checked_name(name)
        with tempfile.TemporaryDirectory(prefix="my-pa-notebook-") as work:
            local = Path(work) / f"{name}.pdf"
            local.write_bytes(pdf)
            local.chmod(0o600)
            self._checked_call(
                ("put", "--content-only", str(local), folder), targets=(folder, f"{name}.pdf")
            )

    def put_document(self, folder: str, name: str, rmdoc: bytes) -> None:
        folder = _checked_folder(folder)
        name = _checked_name(name)
        with tempfile.TemporaryDirectory(prefix="my-pa-notebook-") as work:
            local = Path(work) / f"{name}.rmdoc"
            local.write_bytes(rmdoc)
            local.chmod(0o600)
            self._checked_call(("put", str(local), folder), targets=(folder, f"{name}.rmdoc"))

    def move(self, path: str, folder: str) -> None:
        path = _checked_folder(path)
        _checked_name(path.rpartition("/")[2])
        folder = _checked_folder(folder)
        escaped = _glob_escaped(path)
        self._checked_call(("mv", escaped, folder), targets=(path, escaped, folder))

    def ensure_folder(self, folder: str) -> None:
        self._ensure_folder(_checked_folder(folder))

    # ---- internals --------------------------------------------------------------------

    def _ensure_folder(self, folder: str) -> None:
        parts = folder[1:].split("/")
        for depth in range(len(parts)):
            prefix = "/" + "/".join(parts[: depth + 1])
            if self.stat(prefix) is None:
                self._checked_call(("mkdir", prefix), targets=(prefix,))

    def _checked_call(
        self, arguments: Sequence[str], *, cwd: Path | None = None, targets: Sequence[str] = ()
    ) -> None:
        """Run rmapi once; any non-zero exit raises its closed code.

        `targets`: the call's cloud paths and document names (never the local
        temporary file), hidden before classifying and in the excerpt.
        """
        completed = self._run(arguments, cwd=cwd)
        if completed.returncode != 0:
            raise NotebookDeliveryError(
                classify(completed.output, hide=targets),
                redact(completed.output, hide=targets),
            )

    def _run(self, arguments: Sequence[str], *, cwd: Path | None = None) -> _Completed:
        """Run rmapi once (module docstring); a timeout or a missing binary raises.

        Under `with_time_left` the timeout is min(the configured one, the time
        left), and a call the cap ends is `budget_exhausted`, not `timeout`.
        """
        timeout, capped = self._timeout, False
        if self._deadline is not None:
            left = self._deadline - time.monotonic()
            if left <= 0:
                raise NotebookDeliveryError("budget_exhausted")
            if left < timeout:
                timeout, capped = left, True
        self._cache.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="my-pa-rmapi-home-") as home:
            environment = {
                "RMAPI_CONFIG": str(self._config),
                "HOME": home,
                "XDG_CONFIG_HOME": home,
                "XDG_CACHE_HOME": str(self._cache),
                "PATH": _PATH,
                "LANG": "C.UTF-8",
                # rmapi's own temporary files go where ours do (the overlay's
                # dedicated tmpfs, not the small /tmp).
                "TMPDIR": tempfile.gettempdir(),
            }
            try:
                completed = self._run_process(
                    [self._binary, *arguments],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=timeout,
                    env=environment,
                    cwd=str(cwd) if cwd is not None else home,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                raise NotebookDeliveryError("budget_exhausted" if capped else "timeout") from None
            except (FileNotFoundError, PermissionError):
                raise NotebookDeliveryError("rmapi_missing") from None
        stdout = (completed.stdout or b"").decode("utf-8", "replace")
        stderr = (completed.stderr or b"").decode("utf-8", "replace")
        return _Completed(completed.returncode, stdout, f"{stdout} {stderr}")

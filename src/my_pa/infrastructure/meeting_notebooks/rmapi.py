"""`NotebookDeliveryPort` over the pinned ddvk/rmapi v0.0.35 binary (WP-RMNB N3).

The image installs `rmapi-linux-amd64.tar.gz` v0.0.35 (SHA-256
`117616151d11937446ead6972b0934f97155443087f8406141db38fd1ac8fb25`, checked at
build time) as `/usr/local/bin/rmapi`. This adapter runs it as a subprocess and
nothing else:

* **Fixed program, fixed verbs.** The binary path is a constant of the
  composition (tests pass a fake script); the only verbs are `stat`, `mkdir`
  `get` and `put --force`. Their arguments are a cloud folder and a document name,
  both validated here (absolute, no control character, no `..`, never starting
  with `-`). No URL or host is passed or configurable: the subprocess
  environment is built from scratch, so `RMAPI_HOST`, `RMAPI_AUTH`,
  `RMAPI_DOC` and `RMAPI_TRACE` set on the process can never reach rmapi. Only
  `RMAPI_CONFIG` (the credential file from settings), a private `HOME`, a cache
  directory and a fixed `PATH` are given.
* **Bounded.** Every call has a hard timeout (default 120 s); stdin is
  `/dev/null`, so an expired pairing that makes rmapi ask for a one-time code
  fails at once instead of waiting.
* **Nothing leaks.** stdout and stderr are captured, never logged, and reduced
  to a closed code (`timeout`, `auth_refused`, `unreachable`, `rmapi_missing`,
  `rmapi_error`). The operator CLI may print `detail`, a bounded excerpt with
  every token-like run, URL and e-mail address redacted.
* **Replace in place, never over ink.** `put --force` replaces a document of
  the same name by recreating it, which **deletes any handwriting on it**
  (verified against the real cloud by the operator, 2026-12-05). So
  `has_ink` comes first: it `stat`s the path and, when a document is there,
  `get`s it (an `.rmdoc` zip) into a private directory and reports whether
  the archive holds any `*.rm` page file (one per inked page). The service
  never calls `put` over ink. `--content-only` is never used either: a
  rebuilt PDF would shift the page layout under the ink. The folder is
  created, component by component, only when `stat` says it is missing.

The credential file is read and refreshed by rmapi itself (it rewrites the
user token), which is why the NAS mount is read-write; this module never opens
it.
"""

from __future__ import annotations

import re
import subprocess
import tempfile
import zipfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Final

from my_pa.contracts.ports import NotebookDeliveryError, NotebookDeliveryPort

__all__ = [
    "DEFAULT_TIMEOUT_SECONDS",
    "RMAPI_BINARY",
    "RmapiDelivery",
    "classify",
    "redact",
]

RMAPI_BINARY: Final = "/usr/local/bin/rmapi"
#: The largest downloaded document `has_ink` opens (an `.rmdoc` of a notebook).
MAX_DOCUMENT_BYTES: Final = 200_000_000
DEFAULT_TIMEOUT_SECONDS: Final = 120.0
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
    "token",
    "auth",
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


def classify(output: str) -> str:
    """The closed code of a failed rmapi run, from its own words (never kept)."""
    text = output.casefold()
    if any(marker in text for marker in _UNREACHABLE):
        return "unreachable"
    if any(marker in text for marker in _AUTH):
        return "auth_refused"
    return "rmapi_error"


_REDACTIONS: Final = (
    (re.compile(r"https?://\S+"), "[url]"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "[email]"),
    (re.compile(r"[A-Za-z0-9_\-.=/+]{20,}"), "[redacted]"),
)


def redact(output: str, *, limit: int = 300) -> str:
    """A bounded excerpt of rmapi's output with tokens, URLs and addresses removed."""
    text = " ".join(output.split())
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text[:limit]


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


class RmapiDelivery(NotebookDeliveryPort):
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

    # ---- the port ---------------------------------------------------------------------

    def exists(self, path: str) -> bool:
        code, _ = self._call(("stat", _checked_folder(path)), fail=False)
        if code is None:
            return True
        if code in ("timeout", "auth_refused", "unreachable", "rmapi_missing"):
            raise NotebookDeliveryError(code)
        return False

    def has_ink(self, path: str) -> bool:
        name = _checked_folder(path).rpartition("/")[2]
        _checked_name(name)
        if not self.exists(path):
            return False
        with tempfile.TemporaryDirectory(prefix="my-pa-rmapi-get-") as work:
            self._call(("get", path), fail=True, cwd=Path(work))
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

    def put(self, folder: str, name: str, pdf: bytes) -> str:
        folder = _checked_folder(folder)
        name = _checked_name(name)
        self._ensure_folder(folder)
        with tempfile.TemporaryDirectory(prefix="my-pa-notebook-") as work:
            local = Path(work) / f"{name}.pdf"
            local.write_bytes(pdf)
            local.chmod(0o600)
            self._call(("put", "--force", str(local), folder), fail=True)
        return f"{folder}/{name}"

    # ---- internals --------------------------------------------------------------------

    def _ensure_folder(self, folder: str) -> None:
        parts = folder[1:].split("/")
        for depth in range(len(parts)):
            prefix = "/" + "/".join(parts[: depth + 1])
            if not self.exists(prefix):
                self._call(("mkdir", prefix), fail=True)

    def _call(
        self, arguments: Sequence[str], *, fail: bool, cwd: Path | None = None
    ) -> tuple[str | None, str]:
        """Run rmapi once: `(None, "")` on success, else `(code, redacted detail)` or raise."""
        self._cache.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="my-pa-rmapi-home-") as home:
            environment = {
                "RMAPI_CONFIG": str(self._config),
                "HOME": home,
                "XDG_CONFIG_HOME": home,
                "XDG_CACHE_HOME": str(self._cache),
                "PATH": _PATH,
                "LANG": "C.UTF-8",
            }
            try:
                completed = self._run_process(
                    [self._binary, *arguments],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=self._timeout,
                    env=environment,
                    cwd=str(cwd) if cwd is not None else home,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                return self._failed("timeout", "", fail=fail)
            except (FileNotFoundError, PermissionError):
                return self._failed("rmapi_missing", "", fail=fail)
        if completed.returncode == 0:
            return None, ""
        output = (
            (completed.stdout or b"").decode("utf-8", "replace")
            + " "
            + (completed.stderr or b"").decode("utf-8", "replace")
        )
        return self._failed(classify(output), redact(output), fail=fail)

    @staticmethod
    def _failed(code: str, detail: str, *, fail: bool) -> tuple[str, str]:
        if fail:
            raise NotebookDeliveryError(code, detail)
        return code, detail

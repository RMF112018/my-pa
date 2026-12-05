"""`LocalModelPort` over an Ollama HTTP runtime on the owner's machine (WP-LMR-1).

Standard library only (`urllib`): no client package. The runtime is reached at the
configured base URL, normally the owner's Mac over the tailnet, and three endpoints
are used:

* `GET /api/version` is the availability probe. Its answer (and its failure) is
  cached for `probe_ttl_s` (60 s), so a sweep over a sleeping Mac pays one short
  timeout, not one per item; a call that fails as unreachable marks the probe down
  for the same period.
* `POST /api/embed` with a batch of inputs. Each text is first cut to
  `max_embed_chars` code points and the result reports which were cut. Every vector
  is checked (one per input, one dimension count, finite values) and L2-normalised
  here, so a caller may treat a dot product as a cosine whatever the runtime does.
* `POST /api/chat` for a judgement, non-streaming, with `think` at the configured
  level (`low` by default, for a reasoning model such as gpt-oss; `off` sends the
  boolean `false`), temperature and context from the request, and `format` set to
  the request's JSON schema (or to `json` without one). The user prompt is cut to
  `max_input_chars`. Only `message.content` is read; a reasoning model's
  `message.thinking` is ignored. An answer whose content is not a JSON object is
  asked for once more; a second failure is `LocalModelBadOutput`.

**Failure mapping.** Unreachable, refused, timed out, any HTTP error status, or a
redirect (refused, never followed) is `LocalModelUnavailable`, the error a sweep
answers by skipping. A 2xx answer that is not the shape asked for is
`LocalModelBadOutput`. No error message carries a prompt, a text, a URL or a body.
"""

from __future__ import annotations

import json
import math
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from http.client import HTTPException
from typing import Any, Final
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, OpenerDirector, Request, build_opener

from my_pa.contracts.local_model import (
    EmbedRequest,
    EmbedResult,
    JudgeRequest,
    JudgeResult,
    LocalModelBadOutput,
    LocalModelUnavailable,
)

__all__ = [
    "DEFAULT_MAX_EMBED_CHARS",
    "DEFAULT_PROBE_TTL_S",
    "OllamaLocalModel",
]

#: The longest text sent for one vector, in code points (well inside the model's window).
DEFAULT_MAX_EMBED_CHARS: Final = 8000
#: How long a probe answer, up or down, is trusted.
DEFAULT_PROBE_TTL_S: Final = 60.0
#: The probe never waits longer than this, whatever the call timeout.
_PROBE_TIMEOUT_S: Final = 3.0
#: The judgement reasoning levels; `off` is sent as the boolean `false`.
_THINK_LEVELS: Final = ("off", "low", "medium", "high")
#: The largest response body read.
_MAX_RESPONSE_BYTES: Final = 64 * 1024 * 1024


class _RefuseRedirect(HTTPRedirectHandler):
    """A redirect is never followed: the runtime is one fixed address."""

    def redirect_request(self, *args: object, **kwargs: object) -> None:
        del args, kwargs
        return None


def _default_opener() -> OpenerDirector:
    return build_opener(_RefuseRedirect())


class OllamaLocalModel:
    """The owner's Ollama runtime as a `LocalModelPort`."""

    def __init__(
        self,
        *,
        base_url: str,
        embed_model: str,
        judge_model: str,
        timeout_s: float,
        judge_think: str = "low",
        max_embed_chars: int = DEFAULT_MAX_EMBED_CHARS,
        probe_ttl_s: float = DEFAULT_PROBE_TTL_S,
        opener: OpenerDirector | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if timeout_s <= 0 or max_embed_chars < 1 or probe_ttl_s < 0:
            raise ValueError("timeouts and bounds must be positive")
        if urlsplit(base_url).scheme not in ("http", "https"):
            raise ValueError("the runtime base URL must be http or https")
        self._base = base_url.rstrip("/")
        self.embed_model = embed_model
        self.judge_model = judge_model
        if judge_think not in _THINK_LEVELS:
            raise ValueError("judge_think is off, low, medium or high")
        #: `off` is the boolean `false`; a level is sent as itself.
        self._think: bool | str = False if judge_think == "off" else judge_think
        self._timeout = timeout_s
        self._max_embed_chars = max_embed_chars
        self._probe_ttl = probe_ttl_s
        self._opener = opener or _default_opener()
        self._clock = clock
        self._lock = threading.Lock()
        self._probe: tuple[float, bool] | None = None
        self._runtime_version = ""

    # --- the port ----------------------------------------------------------------------

    def available(self, *, fresh: bool = False) -> bool:
        with self._lock:
            now = self._clock()
            if not fresh and self._probe is not None and now - self._probe[0] < self._probe_ttl:
                return self._probe[1]
        try:
            answer = self._call("GET", "/api/version", None, timeout=_PROBE_TIMEOUT_S)
            version = answer.get("version")
            up = True
        except (LocalModelUnavailable, LocalModelBadOutput):
            version, up = None, False
        with self._lock:
            if isinstance(version, str):
                self._runtime_version = version[:64]
            self._probe = (self._clock(), up)
        return up

    def embed(self, request: EmbedRequest) -> EmbedResult:
        truncated = tuple(len(text) > self._max_embed_chars for text in request.texts)
        inputs = [text[: self._max_embed_chars] for text in request.texts]
        answer = self._call(
            "POST",
            "/api/embed",
            {"model": self.embed_model, "input": inputs, "truncate": True},
            timeout=self._timeout,
        )
        vectors = _vectors(answer.get("embeddings"), expected=len(inputs))
        return EmbedResult(
            vectors=vectors,
            model=self.embed_model,
            dims=len(vectors[0]),
            truncated=truncated,
            runtime_version=self._runtime_version,
        )

    def judge(self, request: JudgeRequest) -> JudgeResult:
        user = request.user[: request.max_input_chars]
        body: dict[str, object] = {
            "model": self.judge_model,
            "messages": [
                {"role": "system", "content": request.system},
                {"role": "user", "content": user},
            ],
            "format": dict(request.json_schema) if request.json_schema is not None else "json",
            "think": self._think,
            "stream": False,
            "options": {"temperature": request.temperature, "num_ctx": request.num_ctx},
        }
        started = self._clock()
        output: Mapping[str, object] | None = None
        for _attempt in range(2):
            answer = self._call("POST", "/api/chat", body, timeout=self._timeout)
            output = _json_object(answer)
            if output is not None:
                break
        if output is None:
            raise LocalModelBadOutput("judge_output_not_a_json_object")
        if not self._runtime_version:
            self.available()
        return JudgeResult(
            output=output,
            model=self.judge_model,
            prompt_version=request.prompt_version,
            runtime_version=self._runtime_version,
            latency_ms=int((self._clock() - started) * 1000),
            input_truncated=len(request.user) > request.max_input_chars,
        )

    # --- HTTP --------------------------------------------------------------------------

    def _call(
        self, method: str, path: str, payload: Mapping[str, object] | None, *, timeout: float
    ) -> dict[str, Any]:
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        # The base URL is an http(s) origin (settings and `__init__` both refuse
        # anything else), so no `file:` or custom scheme can reach `open`.
        request = Request(  # noqa: S310
            f"{self._base}{path}",
            data=data,
            method=method,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        try:
            with self._opener.open(request, timeout=timeout) as response:
                raw = response.read(_MAX_RESPONSE_BYTES + 1)
        except HTTPError as error:
            self._mark_down()
            raise LocalModelUnavailable(f"http_status_{error.code}") from None
        except (URLError, TimeoutError, ConnectionError, HTTPException, OSError):
            self._mark_down()
            raise LocalModelUnavailable("unreachable") from None
        if len(raw) > _MAX_RESPONSE_BYTES:
            raise LocalModelBadOutput("response_too_large")
        try:
            answer = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            raise LocalModelBadOutput("response_not_json") from None
        if not isinstance(answer, dict):
            raise LocalModelBadOutput("response_not_an_object")
        return answer

    def _mark_down(self) -> None:
        with self._lock:
            self._probe = (self._clock(), False)


def _vectors(raw: object, *, expected: int) -> tuple[tuple[float, ...], ...]:
    """Validate the runtime's vectors and return them L2-normalised."""
    if not isinstance(raw, list) or len(raw) != expected:
        raise LocalModelBadOutput("embed_count_mismatch")
    found: list[tuple[float, ...]] = []
    dims: int | None = None
    for vector in raw:
        if not isinstance(vector, list) or not vector:
            raise LocalModelBadOutput("embed_vector_malformed")
        if dims is None:
            dims = len(vector)
        if len(vector) != dims:
            raise LocalModelBadOutput("embed_dims_mismatch")
        try:
            values = tuple(float(value) for value in vector)
        except (TypeError, ValueError):
            raise LocalModelBadOutput("embed_vector_malformed") from None
        found.append(_normalised(values))
    return tuple(found)


def _normalised(values: Sequence[float]) -> tuple[float, ...]:
    if not all(math.isfinite(value) for value in values):
        raise LocalModelBadOutput("embed_vector_not_finite")
    norm = math.sqrt(math.fsum(value * value for value in values))
    if norm == 0.0:
        raise LocalModelBadOutput("embed_vector_zero")
    return tuple(value / norm for value in values)


def _json_object(answer: Mapping[str, Any]) -> Mapping[str, object] | None:
    """The chat answer's content as a JSON object, or `None` when it is not one."""
    message = answer.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str):
        return None
    try:
        parsed = json.loads(content)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None

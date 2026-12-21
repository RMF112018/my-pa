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

import base64
import json
import math
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from http.client import HTTPException
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol, cast
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, OpenerDirector, Request, build_opener

from my_pa.contracts.local_model import (
    EmbedRequest,
    EmbedResult,
    JudgeRequest,
    JudgeResult,
    LocalModelBadOutput,
    LocalModelError,
    LocalModelUnavailable,
    RoutedEmbedRequest,
    RoutedEmbedResult,
    RoutedJudgeRequest,
    RoutedJudgeResult,
    RoutedModelProvenance,
    RoutedOutputContract,
)
from my_pa.domain.modeling.local_model_policy import (
    Authority,
    Mode,
    ObservedModel,
    ProfileKey,
    QualifiedModel,
    Role,
    RoutePolicy,
    RouteRequest,
    SourceKind,
    Status,
    Task,
    TaskProfile,
    Think,
)
from my_pa.domain.modeling.local_model_visual import (
    VisualBinding,
    VisualSource,
    VisualValidationError,
    validate_local_model_visual,
)

if TYPE_CHECKING:
    from my_pa.infrastructure.local_model.ollama_stock import StockOllamaTransport

__all__ = [
    "DEFAULT_EMBED_NUM_CTX",
    "DEFAULT_MAX_EMBED_CHARS",
    "DEFAULT_PROBE_TTL_S",
    "OllamaLocalModel",
    "OllamaServingIdentity",
    "PinOllamaModel",
    "PinnedOllamaResponse",
]

#: The longest text sent for one vector, in code points (well inside the model's window).
DEFAULT_MAX_EMBED_CHARS: Final = 8000
#: The context, in tokens, every unrouted embedding call asks for (`num_ctx`,
#: WP-PDI-20e corrective 2): at least `DEFAULT_MAX_EMBED_CHARS` dense characters
#: (a byte-fallback character is at most 4 tokens of a 2000-character chunk), so
#: the runtime's own smaller default never cuts a chunk silently.
DEFAULT_EMBED_NUM_CTX: Final = 8192
#: How long a probe answer, up or down, is trusted.
DEFAULT_PROBE_TTL_S: Final = 60.0
#: The probe never waits longer than this, whatever the call timeout.
_PROBE_TIMEOUT_S: Final = 3.0
#: The judgement reasoning levels; `off` is sent as the boolean `false`.
_THINK_LEVELS: Final = ("off", "low", "medium", "high")
#: The largest response body read.
_MAX_RESPONSE_BYTES: Final = 64 * 1024 * 1024
#: The capacity endpoint answers a few fields; anything larger is not its answer.
_MAX_CAPACITY_BYTES: Final = 4096
_ROUTED_MAX_RESPONSE_BYTES: Final = 1024 * 1024
_ROUTED_MAX_REQUEST_BYTES: Final = 2_300_000
_ROUTED_MAX_TEXT_BYTES: Final = 128 * 1024
_ROUTED_MAX_SCHEMA_BYTES: Final = 64 * 1024
_ROUTED_MAX_OUTPUT_BYTES: Final = 128 * 1024
_ROUTED_MAX_BATCH: Final = 64
_ROUTED_MAX_VECTOR_DIMENSIONS: Final = 16_384
_SHA256: Final = re.compile(r"[a-f0-9]{64}")
_REVISION: Final = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:+-]{0,127}")


@dataclass(frozen=True, slots=True)
class OllamaServingIdentity:
    """Verified by a trusted local provider, never derived from inference JSON."""

    origin: str
    model: ObservedModel
    cloud_disabled: bool


@dataclass(frozen=True, slots=True)
class PinnedOllamaResponse:
    """Response and metadata from one bound exchange; input completeness must be verified."""

    serving: OllamaServingIdentity
    input_complete: bool
    raw: bytes = field(repr=False)


class PinOllamaModel(Protocol):
    """Trusted request-bound exchange for the exact configured origin.

    The provider must pin the local artifact and establish that cloud execution
    is disabled before requesting bytes. It keeps that binding through the
    reply, uses the fixed origin and endpoint with redirects and environment
    proxies disabled, enforces the absolute monotonic deadline and response
    byte cap, and verifies that all supplied text/image input was processed
    without truncation. Neither mutable inventory nor stock inference response
    fields attest those properties. There is no default provider.
    """

    def __call__(
        self,
        *,
        origin: str,
        endpoint: Literal["/api/chat", "/api/embed"],
        tag: str,
        expected: ObservedModel,
        deadline: float,
        response_limit: int,
        request_bytes: Callable[[OllamaServingIdentity], bytes],
    ) -> PinnedOllamaResponse: ...


class _RefuseRedirect(HTTPRedirectHandler):
    """A redirect is never followed: the runtime is one fixed address."""

    def redirect_request(self, *args: object, **kwargs: object) -> None:
        del args, kwargs
        return None


def _default_opener() -> OpenerDirector:
    return build_opener(_RefuseRedirect())


def _token_truncated(evaluated: object, num_ctx: int, texts: int) -> int:
    """The most texts the runtime may have cut to its context (corrective 2).

    `/api/embed` reports only the batch's total `prompt_eval_count`; a text cut
    to the context counts exactly `num_ctx` of it, so at most `total // num_ctx`
    texts were cut, and none when the total stays under one context. An upper
    bound, 0 when the runtime does not report the count.
    """
    if type(evaluated) is not int or evaluated < num_ctx:
        return 0
    return min(texts, evaluated // num_ctx)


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
        embed_num_ctx: int | None = DEFAULT_EMBED_NUM_CTX,
        probe_ttl_s: float = DEFAULT_PROBE_TTL_S,
        opener: OpenerDirector | None = None,
        clock: Callable[[], float] = time.monotonic,
        routed_policy: RoutePolicy | None = None,
        routed_outputs: Mapping[ProfileKey, RoutedOutputContract] | None = None,
        pin_model: PinOllamaModel | None = None,
        stock_transport: StockOllamaTransport | None = None,
        keep_alive_s: int | None = None,
        capacity_url: str | None = None,
    ) -> None:
        if (
            timeout_s <= 0
            or max_embed_chars < 1
            or probe_ttl_s < 0
            or (embed_num_ctx is not None and embed_num_ctx < 1)
            or (keep_alive_s is not None and keep_alive_s < 1)
        ):
            raise ValueError("timeouts and bounds must be positive")
        if urlsplit(base_url).scheme not in ("http", "https"):
            raise ValueError("the runtime base URL must be http or https")
        if capacity_url is not None and urlsplit(capacity_url).scheme not in ("http", "https"):
            raise ValueError("the capacity URL must be http or https")
        #: Seconds the runtime keeps a model loaded after this caller's last call
        #: (`None`: the runtime's own default, 5 minutes). A pass's calls come
        #: seconds apart, so a short value keeps the model warm within a pass and
        #: frees its memory soon after, instead of holding it until the next pass.
        self._keep_alive_s = keep_alive_s
        #: The Mac's capacity endpoint (`None`: not consulted). When set, the
        #: availability probe first asks it, and a busy or silent answer is
        #: "unavailable": the pass is skipped and its work stays pending.
        self._capacity_url = capacity_url.rstrip("/") if capacity_url else None
        self._base = base_url.rstrip("/")
        self.embed_model = embed_model
        self.judge_model = judge_model
        if judge_think not in _THINK_LEVELS:
            raise ValueError("judge_think is off, low, medium or high")
        #: `off` is the boolean `false`; a level is sent as itself.
        self._think: bool | str = False if judge_think == "off" else judge_think
        self._timeout = timeout_s
        self._max_embed_chars = max_embed_chars
        self._embed_num_ctx = embed_num_ctx
        self._probe_ttl = probe_ttl_s
        self._opener = opener or _default_opener()
        self._clock = clock
        self._lock = threading.Lock()
        self._probe: tuple[float, bool] | None = None
        self._runtime_version = ""
        self._routed_policy = routed_policy
        self._pin_model = pin_model
        if stock_transport is not None and (
            pin_model is not None or stock_transport.origin != self._base
        ):
            raise ValueError("stock Ollama requires the same origin and no attested transport")
        self._stock_transport = stock_transport
        if pin_model is not None:
            _check_routed_origin(base_url)
        self._routed_outputs = {
            profile: (contract, _encode_output_schema(contract))
            for profile, contract in (routed_outputs or {}).items()
        }

    # --- the port ----------------------------------------------------------------------

    def available(self, *, fresh: bool = False) -> bool:
        if self._stock_transport is not None:
            return False
        with self._lock:
            now = self._clock()
            if not fresh and self._probe is not None and now - self._probe[0] < self._probe_ttl:
                return self._probe[1]
        if not self._capacity_ok():
            with self._lock:
                self._probe = (self._clock(), False)
            return False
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
        if self._stock_transport is not None:
            raise LocalModelUnavailable("stock_ollama_requires_typed_request")
        truncated = tuple(len(text) > self._max_embed_chars for text in request.texts)
        inputs = [text[: self._max_embed_chars] for text in request.texts]
        # A caller's shorter budget bounds this call (WP-PDI-13), never a longer one.
        capped = request.timeout_s is not None and request.timeout_s < self._timeout
        timeout = self._timeout if not capped or request.timeout_s is None else request.timeout_s
        # The context is asked for explicitly, as the routed path does (WP-PDI-20e
        # corrective 2); `truncate` stays the safety net, and what it may have cut
        # is counted (`token_truncated`), never silent.
        payload: dict[str, object] = {"model": self.embed_model, "input": inputs, "truncate": True}
        if self._keep_alive_s is not None:
            payload["keep_alive"] = self._keep_alive_s
        if self._embed_num_ctx is not None:  # `None`: the payload as before (corrective 3)
            payload["options"] = {"num_ctx": self._embed_num_ctx}
        answer = self._call("POST", "/api/embed", payload, timeout=timeout, capped=capped)
        vectors = _vectors(answer.get("embeddings"), expected=len(inputs))
        return EmbedResult(
            vectors=vectors,
            model=self.embed_model,
            dims=len(vectors[0]),
            truncated=truncated,
            runtime_version=self._runtime_version,
            token_truncated=0
            if self._embed_num_ctx is None
            else _token_truncated(
                answer.get("prompt_eval_count"), self._embed_num_ctx, len(inputs)
            ),
        )

    def judge(self, request: JudgeRequest) -> JudgeResult:
        if self._stock_transport is not None:
            raise LocalModelUnavailable("stock_ollama_requires_typed_request")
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
        if self._keep_alive_s is not None:
            body["keep_alive"] = self._keep_alive_s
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

    def _select_route(
        self,
        route: RouteRequest,
        role: Role,
        authorization_sha256: str,
        current_authorization_sha256: str | None,
        caller_deadline: float,
        started: float,
    ) -> tuple[TaskProfile, QualifiedModel, float]:
        # Check for an explicit transport before touching any caller payload.
        if self._pin_model is None and self._stock_transport is None:
            raise LocalModelUnavailable("routed_serving_identity_unavailable")
        policy = self._routed_policy
        if policy is None:
            raise LocalModelUnavailable("routed_policy_unavailable")
        if (
            route.authority is not Authority.PERMITTED
            or not _matches(authorization_sha256, _SHA256)
            or not _matches(current_authorization_sha256, _SHA256)
            or authorization_sha256 != current_authorization_sha256
        ):
            raise LocalModelUnavailable("routed_authority_unverified")
        if (
            type(route.remaining_ms) is not int
            or not 0 < route.remaining_ms <= 2**53
            or not _finite_seconds(caller_deadline)
            or not _finite_seconds(self._timeout)
            or caller_deadline <= started
        ):
            raise LocalModelUnavailable("routed_deadline")
        profile = policy.profiles.get(route.profile.task)
        if profile is None or profile.mode is not Mode.ACTIVE:
            raise LocalModelUnavailable("routed_profile_unavailable")
        decision = policy.decide(route_request=route)
        selected = decision.reviewer if role is Role.INDEPENDENT else decision.selected
        if (
            decision.status is not Status.ROUTED
            or selected is None
            or selected.qualification.role is not role
        ):
            raise LocalModelUnavailable("routed_role_unavailable")
        deadline = min(
            caller_deadline,
            started + min(self._timeout, profile.max_latency_ms / 1000, route.remaining_ms / 1000),
        )
        self._remaining(deadline)
        return profile, selected, deadline

    def _remaining(self, deadline: float) -> float:
        seconds = deadline - self._clock()
        if not math.isfinite(seconds) or seconds <= 0:
            raise LocalModelUnavailable("routed_deadline")
        return seconds

    def embed_routed(
        self, request: RoutedEmbedRequest, *, current_authorization_sha256: str | None
    ) -> RoutedEmbedResult:
        profile, selected, deadline = self._select_route(
            request.route,
            Role.EMBEDDING,
            request.authorization_sha256,
            current_authorization_sha256,
            request.deadline,
            self._clock(),
        )
        if selected.model.tag != self.embed_model:
            raise LocalModelUnavailable("routed_embedding_space_mismatch")
        if not _bounded_tuple(request.texts, _ROUTED_MAX_BATCH):
            raise LocalModelBadOutput("routed_input_bound")
        text_bound = min(self._max_embed_chars, profile.context_tokens, _ROUTED_MAX_TEXT_BYTES)
        if (
            sum(_bounded_text_bytes(item, text_bound) for item in request.texts)
            > _ROUTED_MAX_TEXT_BYTES
        ):
            raise LocalModelBadOutput("routed_input_bound")
        answer, provenance = self._post_routed(
            "/api/embed",
            {
                "model": selected.model.tag,
                "input": request.texts,
                "truncate": False,
                "options": {"num_ctx": profile.context_tokens},
            },
            selected,
            deadline,
        )
        vectors = _routed_vectors(answer.get("embeddings"), count=len(request.texts))
        self._remaining(deadline)
        return RoutedEmbedResult(
            EmbedResult(
                vectors,
                selected.model.tag,
                len(vectors[0]),
                (False,) * len(vectors),
                selected.qualification.runtime,
            ),
            selected.qualification,
            provenance,
        )

    def judge_routed(
        self,
        request: RoutedJudgeRequest,
        *,
        current_authorization_sha256: str | None,
        current_visual_binding: VisualBinding | None = None,
        authorize_dispatch: Callable[[], bool] | None = None,
    ) -> RoutedJudgeResult:
        started = self._clock()
        profile, selected, deadline = self._select_route(
            request.route,
            request.role,
            request.authorization_sha256,
            current_authorization_sha256,
            request.deadline,
            started,
        )
        if request.role is Role.EMBEDDING or not _matches(request.prompt_version, _REVISION):
            raise LocalModelBadOutput("routed_judge_request_invalid")
        configured = self._routed_outputs.get(profile.key)
        if (
            configured is None
            or configured[0].output_contract != profile.output_contract
            or configured[0].validator != profile.validator
        ):
            raise LocalModelUnavailable("routed_validator_unavailable")
        contract, schema_json = configured
        # Also reserve space for model output. The runtime applies the model's
        # actual tokenizer and configured context limit.
        text_bound = min(profile.context_tokens - profile.output_tokens, _ROUTED_MAX_TEXT_BYTES)
        text_bytes = _bounded_text_bytes(request.system, text_bound)
        text_bytes += _bounded_text_bytes(request.user, text_bound)
        if text_bytes > text_bound or profile.output_tokens <= 0:
            raise LocalModelBadOutput("routed_input_bound")
        user_message: dict[str, object] = {"role": "user", "content": request.user}
        if request.route.profile.task is Task.VISUAL_OBSERVATION:
            if self._stock_transport is not None:
                raise LocalModelUnavailable("stock_ollama_visual_unavailable")
            user_message["images"] = [_validated_png(request, current_visual_binding)]
        elif request.image is not None or current_visual_binding is not None:
            raise LocalModelBadOutput("routed_unexpected_image")
        answer, provenance = self._post_routed(
            "/api/chat",
            {
                "model": selected.model.tag,
                "messages": [{"role": "system", "content": request.system}, user_message],
                "format": _strict_object(schema_json, "routed_schema_invalid"),
                "think": _routed_think(profile.think),
                "stream": False,
                "options": {
                    "temperature": 0,
                    "num_ctx": profile.context_tokens,
                    "num_predict": profile.output_tokens,
                },
            },
            selected,
            deadline,
            authorize_dispatch=authorize_dispatch,
        )
        output = _routed_judgment(answer)
        try:
            accepted = contract.accepts(request, output)
        except Exception:
            raise LocalModelBadOutput("routed_output_rejected") from None
        if accepted is not True:
            raise LocalModelBadOutput("routed_output_rejected")
        self._remaining(deadline)
        return RoutedJudgeResult(
            JudgeResult(
                output,
                selected.model.tag,
                request.prompt_version,
                selected.qualification.runtime,
                int((self._clock() - started) * 1000),
                False,
            ),
            selected.qualification,
            provenance,
        )

    def _post_routed(
        self,
        endpoint: Literal["/api/chat", "/api/embed"],
        payload: dict[str, object],
        selected: QualifiedModel,
        deadline: float,
        *,
        authorize_dispatch: Callable[[], bool] | None = None,
    ) -> tuple[dict[str, object], RoutedModelProvenance]:
        if self._stock_transport is not None:
            return (
                self._stock_transport._exchange(
                    endpoint, payload, selected, deadline, authorize_dispatch=authorize_dispatch
                ),
                RoutedModelProvenance.STOCK_OBSERVED,
            )
        if authorize_dispatch is not None:
            raise LocalModelUnavailable("routed_stock_authorization_callback_requires_stock")
        pin_model = self._pin_model
        if pin_model is None:
            raise LocalModelUnavailable("routed_serving_identity_unavailable")
        expected = ObservedModel(selected.model.digest, selected.qualification.runtime, local=True)
        calls = 0
        submitted = False
        exchange_open = True
        release_error: LocalModelError | None = None

        def request_bytes(serving: OllamaServingIdentity) -> bytes:
            nonlocal calls, submitted, release_error
            calls += 1
            try:
                if (
                    not exchange_open
                    or calls != 1
                    or not _verified_serving(serving, self._base, expected)
                ):
                    raise LocalModelUnavailable("routed_serving_identity_mismatch")
                self._remaining(deadline)
                data = _json_wire_bytes(payload, "routed_request_invalid")
                if len(data) > _ROUTED_MAX_REQUEST_BYTES:
                    raise LocalModelBadOutput("routed_input_bound")
                self._remaining(deadline)
            except LocalModelError as error:
                release_error = error
                raise
            submitted = True
            return data

        self._remaining(deadline)
        try:
            response = pin_model(
                origin=self._base,
                endpoint=endpoint,
                tag=selected.model.tag,
                expected=expected,
                deadline=deadline,
                response_limit=_ROUTED_MAX_RESPONSE_BYTES,
                request_bytes=request_bytes,
            )
        except Exception as error:
            self._remaining(deadline)
            if error is release_error:
                raise
            raise LocalModelUnavailable("routed_transport_unavailable") from None
        finally:
            exchange_open = False
        self._remaining(deadline)
        if calls != 1 or not submitted or not _verified_response(response, self._base, expected):
            raise LocalModelUnavailable("routed_serving_identity_mismatch")
        if response.input_complete is not True:
            raise LocalModelUnavailable("routed_input_completeness_unverified")
        if len(response.raw) > _ROUTED_MAX_RESPONSE_BYTES:
            raise LocalModelBadOutput("routed_response_bound")
        answer = _strict_object(response.raw, "routed_response_invalid")
        if answer.get("model") != selected.model.tag:
            raise LocalModelUnavailable("routed_serving_identity_mismatch")
        self._remaining(deadline)
        return answer, RoutedModelProvenance.ATTESTED

    # --- HTTP --------------------------------------------------------------------------

    def _call(
        self,
        method: str,
        path: str,
        payload: Mapping[str, object] | None,
        *,
        timeout: float,
        capped: bool = False,
    ) -> dict[str, Any]:
        """One HTTP call; a failure marks the runtime down for the probe's TTL.

        Except a timeout the caller shortened (`capped`, WP-PDI-13): the caller's
        own budget ran out, which says nothing about the runtime, so it raises
        `caller_timeout` and leaves the cached probe as it was.
        """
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
        except (URLError, TimeoutError, ConnectionError, HTTPException, OSError) as error:
            if capped and _is_timeout(error):
                raise LocalModelUnavailable("caller_timeout") from None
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

    def _capacity_ok(self) -> bool:
        """Whether the Mac reports room for a model (`True` when no endpoint is set).

        Fails closed: an unreachable, slow, malformed or busy answer means no
        model work this pass. Only an object with `"ok": true` lets it go on.
        """
        if self._capacity_url is None:
            return True
        # Validated http(s) in `__init__`, so no `file:` or custom scheme reaches `open`.
        request = Request(  # noqa: S310
            self._capacity_url, method="GET", headers={"Accept": "application/json"}
        )
        try:
            with self._opener.open(request, timeout=_PROBE_TIMEOUT_S) as response:
                raw = response.read(_MAX_CAPACITY_BYTES + 1)
        except (URLError, TimeoutError, ConnectionError, HTTPException, OSError):
            return False
        if len(raw) > _MAX_CAPACITY_BYTES:
            return False
        try:
            answer = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            return False
        return isinstance(answer, dict) and answer.get("ok") is True

    def _mark_down(self) -> None:
        with self._lock:
            self._probe = (self._clock(), False)


def _is_timeout(error: BaseException) -> bool:
    """A socket timeout, raised directly (a read) or wrapped by urllib (a connect)."""
    return isinstance(error, TimeoutError) or (
        isinstance(error, URLError) and isinstance(error.reason, TimeoutError)
    )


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


def _matches(value: object, pattern: re.Pattern[str]) -> bool:
    return type(value) is str and pattern.fullmatch(value) is not None


def _finite_seconds(value: object) -> bool:
    if type(value) is int:
        return -(2**53) <= value <= 2**53
    return type(value) is float and math.isfinite(value)


def _bounded_tuple(value: object, limit: int) -> bool:
    return type(value) is tuple and 0 < len(value) <= limit


def _verified_serving(serving: object, origin: str, expected: ObservedModel) -> bool:
    return (
        type(serving) is OllamaServingIdentity
        and serving.origin == origin
        and type(serving.model) is ObservedModel
        and serving.cloud_disabled is True
        and serving.model.local is True
        and serving.model == expected
    )


def _verified_response(response: object, origin: str, expected: ObservedModel) -> bool:
    return (
        type(response) is PinnedOllamaResponse
        and type(response.raw) is bytes
        and _verified_serving(response.serving, origin, expected)
    )


def _check_routed_origin(url: str) -> None:
    try:
        parsed = urlsplit(url)
        port_ok = parsed.port is None or parsed.port > 0
    except ValueError:
        raise ValueError("invalid routed Ollama origin") from None
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or not port_ok
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
        or any(char.isspace() or ord(char) < 32 for char in url)
    ):
        raise ValueError("invalid routed Ollama origin")


def _json_wire_bytes(value: object, reason: str) -> bytes:
    try:
        return json.dumps(value, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        raise LocalModelBadOutput(reason) from None


def _no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON member")
        result[key] = value
    return result


def _strict_float(value: str) -> float:
    found = float(value)
    if not math.isfinite(found):
        raise ValueError("non-finite JSON number")
    return found


def _strict_object(raw: bytes, reason: str) -> dict[str, object]:
    try:
        parsed = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_no_duplicate_keys,
            parse_float=_strict_float,
            parse_constant=_strict_float,
        )
        json.dumps(parsed, ensure_ascii=False).encode("utf-8")
    except (ValueError, RecursionError, OverflowError):
        raise LocalModelBadOutput(reason) from None
    if not isinstance(parsed, dict):
        raise LocalModelBadOutput(reason)
    return parsed


def _encode_output_schema(contract: RoutedOutputContract) -> bytes:
    if (
        contract.schema.get("type") != "object"
        or contract.schema.get("additionalProperties") is not False
    ):
        raise ValueError("routed output schema must describe a closed object")
    encoded = _json_wire_bytes(dict(contract.schema), "routed_schema_invalid")
    if len(encoded) > _ROUTED_MAX_SCHEMA_BYTES:
        raise ValueError("routed output schema exceeds its byte limit")
    pending: list[object] = [_strict_object(encoded, "routed_schema_invalid")]
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            if any(key in node for key in ("$schema", "$ref", "$dynamicRef", "$recursiveRef")):
                raise ValueError("routed output schema must be self-contained")
            pending.extend(node.values())
        elif isinstance(node, list):
            pending.extend(node)
    return encoded


def _bounded_text_bytes(text: object, limit: int) -> int:
    if type(text) is not str or not 0 < len(text) <= limit:
        raise LocalModelBadOutput("routed_input_bound")
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError:
        raise LocalModelBadOutput("routed_input_invalid_utf8") from None
    if size > limit:
        raise LocalModelBadOutput("routed_input_bound")
    return size


def _validated_png(request: RoutedJudgeRequest, current: VisualBinding | None) -> str:
    image = request.image
    if (
        image is None
        or current is None
        or current.authorization_sha256 != request.authorization_sha256
        or image.binding.authorization_sha256 != request.authorization_sha256
    ):
        raise LocalModelBadOutput("routed_image_unverified")
    source_map = {
        SourceKind.NOTEBOOK: VisualSource.NOTEBOOK,
        SourceKind.PROJECT_DOCUMENT: VisualSource.PROJECT_DOCUMENT,
    }
    if image.binding.source_kind is not source_map.get(request.route.source.kind):
        raise LocalModelBadOutput("routed_image_unverified")
    try:
        checked = validate_local_model_visual(
            image.image, mime=image.mime, presented=image.binding, current=current
        )
    except VisualValidationError:
        raise LocalModelBadOutput("routed_image_unverified") from None
    return base64.b64encode(checked.image).decode("ascii")


def _routed_think(option: Think) -> bool | str:
    if option is Think.OFF:
        return False
    if option is Think.ON:
        return True
    return option.value


def _routed_judgment(answer: Mapping[str, object]) -> dict[str, object]:
    message = answer.get("message")
    if (
        answer.get("done") is not True
        or answer.get("done_reason") != "stop"
        or not isinstance(message, dict)
        or message.get("role") != "assistant"
        or message.get("tool_calls") not in (None, [])
    ):
        raise LocalModelBadOutput("routed_judge_incomplete")
    content = message.get("content")
    _bounded_text_bytes(content, _ROUTED_MAX_OUTPUT_BYTES)
    return _strict_object(cast(str, content).encode("utf-8"), "routed_judge_invalid_json")


def _routed_vectors(raw: object, *, count: int) -> tuple[tuple[float, ...], ...]:
    if not isinstance(raw, list) or len(raw) != count:
        raise LocalModelBadOutput("routed_embed_count_mismatch")
    if any(
        not isinstance(vector, list)
        or not 0 < len(vector) <= _ROUTED_MAX_VECTOR_DIMENSIONS
        or any(type(value) not in (int, float) for value in vector)
        for vector in raw
    ):
        raise LocalModelBadOutput("routed_embed_invalid_vector")
    try:
        vectors = _vectors(raw, expected=count)
    except OverflowError:
        raise LocalModelBadOutput("routed_embed_invalid_vector") from None
    if any(not math.isclose(math.hypot(*vector), 1.0, rel_tol=1e-9) for vector in vectors):
        raise LocalModelBadOutput("routed_embed_invalid_vector")
    return vectors

"""Request-bound transport for an independently controlled Ollama v0.24.0 host."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import re
import ssl
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Lock, current_thread
from typing import Literal
from urllib.parse import urlsplit

from my_pa.domain.modeling.local_model_policy import ObservedModel
from my_pa.infrastructure.local_model.ollama import (
    OllamaServingIdentity,
    PinnedOllamaResponse,
    PinOllamaModel,
)
from my_pa.infrastructure.local_model.ollama_artifacts import (
    ArtifactRootStamp,
    OllamaControlError,
    artifact_root_stamp,
    json_object,
    remaining,
    valid_model,
    verify_model_artifact,
)

_Endpoint = Literal["/api/chat", "/api/embed"]
_VERSION = "0.24.0"
_HEADER_LIMIT = 8192
_INVENTORY_LIMIT = 1024**2
_REQUEST_LIMIT = 2_300_000
_HEX = re.compile(r"[a-f0-9]{64}")
_HOST = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?")
_HEADER = re.compile(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+")


@dataclass(frozen=True, slots=True)
class OllamaHostLease:
    """Evidence from the trusted controller, independent of daemon HTTP metadata.

    Controls must hold for the whole context, including any already resident runner.
    The evidence identity binds the request to the controlled listener incarnation.
    Only supply an artifact generation when independently enforced immutability
    identifies the entire backing tree throughout and between matching leases,
    including paths, layers, and writable aliases. A tag or catalog digest
    cannot serve as this generation evidence.
    """

    origin: str
    address: str
    certificate_sha256: str
    model_root: Path
    tag: str
    model_digest: str
    incarnation_sha256: str
    valid_until: float
    local_egress_enforced: bool
    backing_store_immutable: bool
    listener_and_runners_bound: bool
    artifact_generation_sha256: str | None = None


_AcquireHostControl = Callable[
    [str, str, ObservedModel, float, Callable[[], bool]],
    AbstractContextManager[OllamaHostLease],
]


class ControlledOllama:
    """Use a fixed owner endpoint, with an owner control lease required on every call.

    The trusted controller protects the listener throughout the prepared scope.
    Synchronous setup must complete before the preparation expiry to yield a
    callable. Context entry and cleanup run outside the serving deadline. On
    every exit, the controller must consult the supplied submission indicator.
    If set, including after a successful reply or a handled failure, it must
    retain effective protections until independently verified runtime drain.
    HTTP inventory, terminal replies and transport timeout cannot prove drain.
    """

    def __init__(
        self,
        *,
        origin: str,
        address: str,
        certificate_sha256: str,
        model_root: Path,
        acquire_host_control: _AcquireHostControl,
    ) -> None:
        try:
            parsed = urlsplit(origin)
            host, port = parsed.hostname, parsed.port
            ip = ipaddress.ip_address(address)
        except ValueError:
            raise ValueError("ollama_controlled_endpoint_invalid") from None
        if (
            host is None
            or not _HOST.fullmatch(host)
            or ".." in host
            or origin != f"https://{host}" + (f":{port}" if port is not None else "")
            or port == 0
            or "%" in address
            or ip.is_unspecified
            or ip.is_multicast
            or ip.is_link_local
            or (not ip.is_private and ip not in ipaddress.ip_network("100.64.0.0/10"))
            or not _HEX.fullmatch(certificate_sha256)
            or not model_root.is_absolute()
        ):
            raise ValueError("ollama_controlled_endpoint_invalid")
        self._origin = origin
        self._host = host
        self._port = 443 if port is None else port
        self._address = str(ip)
        self._certificate = certificate_sha256
        self._model_root = model_root
        self._acquire = acquire_host_control
        self._artifact_lock = Lock()
        self._verified_artifact: tuple[tuple[str, ...], ArtifactRootStamp] | None = None

    @contextmanager
    def prepare(
        self, *, tag: str, expected: ObservedModel, valid_until: float
    ) -> Iterator[PinOllamaModel]:
        """Prepare one serving exchange before the caller starts its request budget.

        The fresh request deadline can be earlier than the prepared scope expiry.
        Enter, invoke and exit on the same thread. No serving operation owns
        preparation, cleanup or cancellation/drain of a possible runtime POST.
        """
        if (
            type(expected) is not ObservedModel
            or expected.runtime != _VERSION
            or expected.local is not True
            or not valid_model(tag, expected.digest)
        ):
            raise OllamaControlError("ollama_controlled_request_scope")
        remaining(valid_until)
        scope = _PreparedScope()

        def may_have_submitted() -> bool:
            return scope.may_have_submitted

        with (
            self._invalidate_artifact_on_error(),
            self._acquire(self._origin, tag, expected, valid_until, may_have_submitted) as lease,
            closing(scope),
        ):
            self._check_control(lease, tag, expected, valid_until)
            self._verify_artifact(lease, expected, valid_until)
            try:
                # Avoid enabling TLS key logging via the environment.
                tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                tls.load_default_certs(ssl.Purpose.SERVER_AUTH)
            except OSError:
                raise OllamaControlError("ollama_tls_trust_unavailable") from None
            self._check_control(lease, tag, expected, valid_until)
            serving = OllamaServingIdentity(self._origin, expected, cloud_disabled=True)

            def serve(
                *,
                origin: str,
                endpoint: _Endpoint,
                tag: str,
                expected: ObservedModel,
                deadline: float,
                response_limit: int,
                request_bytes: Callable[[OllamaServingIdentity], bytes],
            ) -> PinnedOllamaResponse:
                scope.claim()
                if (
                    origin != serving.origin
                    or endpoint not in ("/api/chat", "/api/embed")
                    or tag != lease.tag
                    or type(expected) is not ObservedModel
                    or expected != serving.model
                    or not deadline <= valid_until
                    or type(response_limit) is not int
                    or not 0 < response_limit <= _INVENTORY_LIMIT
                ):
                    raise OllamaControlError("ollama_controlled_request_scope")
                remaining(deadline)
                try:
                    asyncio.get_running_loop()
                except RuntimeError:
                    pass
                else:
                    raise OllamaControlError("ollama_controlled_sync_entry_required")

                raw = asyncio.run(
                    self._exchange(
                        tls, scope, endpoint, tag, serving, deadline, response_limit, request_bytes
                    ),
                    debug=False,
                )
                scope.check(deadline)
                return PinnedOllamaResponse(serving, input_complete=True, raw=raw)

            yield serve

    @contextmanager
    def _invalidate_artifact_on_error(self) -> Iterator[None]:
        try:
            yield
        except BaseException:
            with self._artifact_lock:
                self._verified_artifact = None
            raise

    def _verify_artifact(
        self, lease: OllamaHostLease, expected: ObservedModel, deadline: float
    ) -> None:
        with self._artifact_lock:
            generation = lease.artifact_generation_sha256
            if generation is None:
                self._verified_artifact = None
                verify_model_artifact(self._model_root, lease.tag, expected.digest, deadline)
                return

            identity = (
                lease.origin,
                lease.address,
                lease.certificate_sha256,
                expected.runtime,
                lease.tag,
                expected.digest,
                lease.incarnation_sha256,
                generation,
            )
            previous = self._verified_artifact
            # Clear before any refresh work. A failed stamp or hash cannot leave
            # a previous generation available to another preparation.
            self._verified_artifact = None
            stamp = artifact_root_stamp(self._model_root, lease.tag, expected.digest, deadline)
            key = (identity, stamp)
            if key != previous:
                verify_model_artifact(self._model_root, lease.tag, expected.digest, deadline)
                if (
                    artifact_root_stamp(self._model_root, lease.tag, expected.digest, deadline)
                    != stamp
                ):
                    raise OllamaControlError("ollama_artifact_changed_during_verification")
            self._verified_artifact = key

    def _check_control(
        self, lease: OllamaHostLease, tag: str, expected: ObservedModel, deadline: float
    ) -> None:
        remaining(deadline)
        if (
            type(lease) is not OllamaHostLease
            or lease.origin != self._origin
            or lease.address != self._address
            or lease.certificate_sha256 != self._certificate
            or lease.model_root != self._model_root
            or lease.tag != tag
            or lease.model_digest != expected.digest
            or not _HEX.fullmatch(lease.incarnation_sha256)
            or (
                lease.artifact_generation_sha256 is not None
                and not _HEX.fullmatch(lease.artifact_generation_sha256)
            )
            or not deadline <= lease.valid_until < float("inf")
            or lease.local_egress_enforced is not True
            or lease.backing_store_immutable is not True
            or lease.listener_and_runners_bound is not True
        ):
            raise OllamaControlError("ollama_host_control_unverified")

    async def _exchange(
        self,
        tls: ssl.SSLContext,
        scope: _PreparedScope,
        endpoint: _Endpoint,
        tag: str,
        serving: OllamaServingIdentity,
        deadline: float,
        response_limit: int,
        request_bytes: Callable[[OllamaServingIdentity], bytes],
    ) -> bytes:
        try:
            async with asyncio.timeout(remaining(deadline)):
                status = await self._request(tls, scope, "/api/status", deadline, _INVENTORY_LIMIT)
                version = await self._request(
                    tls, scope, "/api/version", deadline, _INVENTORY_LIMIT
                )
                catalog = await self._request(tls, scope, "/api/tags", deadline, _INVENTORY_LIMIT)
                _check_inventory(status, version, catalog, tag, serving.model.digest)
                alias = tag + ":local"

                def prepare() -> bytes:
                    return _local_request(request_bytes(serving), endpoint, tag, alias)

                answer = await self._request(
                    tls, scope, endpoint, deadline, response_limit, prepare
                )
                raw = _terminal_response(answer, endpoint, alias, tag)
                if len(raw) > response_limit:
                    raise OllamaControlError("ollama_response_limit")
                remaining(deadline)
                return raw
        except (OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            raise OllamaControlError("ollama_transport_unavailable") from None

    async def _request(
        self,
        tls: ssl.SSLContext,
        scope: _PreparedScope,
        endpoint: str,
        deadline: float,
        limit: int,
        prepare: Callable[[], bytes] | None = None,
    ) -> dict[str, object]:
        scope.check(deadline)
        reader, writer = await asyncio.open_connection(
            self._address,
            self._port,
            ssl=tls,
            server_hostname=self._host,
            ssl_handshake_timeout=remaining(deadline),
            limit=_HEADER_LIMIT,
        )
        try:
            peer = writer.get_extra_info("ssl_object")
            der = peer.getpeercert(binary_form=True) if peer is not None else None
            if not der or hashlib.sha256(der).hexdigest() != self._certificate:
                raise OllamaControlError("ollama_tls_peer_mismatch")
            scope.check(deadline)
            host = self._origin.removeprefix("https://")
            headers = f"Host: {host}\r\nConnection: close\r\nAccept: application/json\r\n"
            if prepare is None:
                request = f"GET {endpoint} HTTP/1.1\r\n{headers}\r\n".encode("ascii")
                body = b""
            else:
                body = prepare()
                headers += f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
                request = f"POST {endpoint} HTTP/1.1\r\n{headers}\r\n".encode("ascii")
            scope.write(writer, request, body, deadline, inference=prepare is not None)
            await writer.drain()
            return json_object(await _response(reader, limit))
        finally:
            # No wait for a peer TLS close alert outside the caller's deadline.
            writer.transport.abort()


class _PreparedScope:
    def __init__(self) -> None:
        self._owner = current_thread()
        self._open = True
        self._used = False
        self._may_have_submitted = False
        self._write_gate = Lock()

    @property
    def may_have_submitted(self) -> bool:
        return self._may_have_submitted

    def claim(self) -> None:
        if current_thread() is not self._owner or not self._open or self._used:
            raise OllamaControlError("ollama_prepared_scope_unavailable")
        self._used = True

    def check(self, deadline: float) -> None:
        if not self._open:
            raise OllamaControlError("ollama_prepared_scope_unavailable")
        remaining(deadline)

    def close(self) -> None:
        with self._write_gate:
            self._open = False

    def write(
        self,
        writer: asyncio.StreamWriter,
        request: bytes,
        body: bytes,
        deadline: float,
        *,
        inference: bool,
    ) -> None:
        # Serialize the nonblocking enqueue with a concurrent scope exit.
        if not self._write_gate.acquire(blocking=False):
            raise OllamaControlError("ollama_prepared_scope_unavailable")
        try:
            self.check(deadline)
            if inference:
                # A write can fail after queuing bytes. Arm before either write.
                self._may_have_submitted = True
            writer.write(request)
            if body:
                writer.write(body)
        finally:
            self._write_gate.release()


async def _response(reader: asyncio.StreamReader, limit: int) -> bytes:
    raw = await reader.readuntil(b"\r\n\r\n")
    status, *lines = raw[:-4].split(b"\r\n")
    if (
        len(raw) > _HEADER_LIMIT
        or len(lines) > 40
        or not re.fullmatch(rb"HTTP/1\.1 200(?: [ -~]*)?", status)
    ):
        raise OllamaControlError("ollama_http_response")
    headers: dict[bytes, bytes] = {}
    for line in lines:
        key, sep, value = line.partition(b":")
        key = key.lower()
        if (
            not sep
            or not _HEADER.fullmatch(key)
            or key in headers
            or not re.fullmatch(rb"[\t -~]*", value)
        ):
            raise OllamaControlError("ollama_http_header")
        headers[key] = value.strip()
    content_type = headers.get(b"content-type", b"").split(b";", 1)[0].lower()
    if content_type != b"application/json" or b"content-encoding" in headers:
        raise OllamaControlError("ollama_http_content_type")
    length = headers.get(b"content-length")
    transfer = headers.get(b"transfer-encoding")
    if transfer == b"chunked" and length is None:
        return await _chunks(reader, limit)
    if transfer is not None or length is None or not re.fullmatch(rb"[0-9]{1,9}", length):
        raise OllamaControlError("ollama_http_framing")
    size = int(length)
    if not 0 < size <= limit:
        raise OllamaControlError("ollama_response_limit")
    return await reader.readexactly(size)


async def _chunks(reader: asyncio.StreamReader, limit: int) -> bytes:
    body = bytearray()
    for _ in range(4096):
        line = await reader.readuntil(b"\r\n")
        if not re.fullmatch(rb"[0-9a-fA-F]{1,8}\r\n", line):
            raise OllamaControlError("ollama_http_framing")
        size = int(line, 16)
        if len(body) + size > limit:
            raise OllamaControlError("ollama_response_limit")
        body.extend(await reader.readexactly(size))
        if await reader.readexactly(2) != b"\r\n":
            raise OllamaControlError("ollama_http_framing")
        if size == 0:
            return bytes(body)
    raise OllamaControlError("ollama_http_chunk_limit")


def _check_inventory(
    status: dict[str, object],
    version: dict[str, object],
    catalog: dict[str, object],
    tag: str,
    digest: str,
) -> None:
    cloud = status.get("cloud")
    if (
        not isinstance(cloud, dict)
        or cloud.keys() != {"disabled", "source"}
        or cloud.get("disabled") is not True
        or cloud.get("source") not in ("env", "config", "both")
        or version != {"version": _VERSION}
    ):
        raise OllamaControlError("ollama_controlled_status")
    models = catalog.get("models")
    if not isinstance(models, list):
        raise OllamaControlError("ollama_controlled_catalog")
    matching = [
        model
        for model in models
        if isinstance(model, dict) and (model.get("model") == tag or model.get("name") == tag)
    ]
    if len(matching) != 1:
        raise OllamaControlError("ollama_controlled_catalog")
    model = matching[0]
    if (
        model.get("model") != tag
        or model.get("name") != tag
        or model.get("digest") != digest
        or "remote_model" in model
        or "remote_host" in model
    ):
        raise OllamaControlError("ollama_controlled_catalog")


def _local_request(raw: bytes, endpoint: _Endpoint, tag: str, alias: str) -> bytes:
    if len(raw) > _REQUEST_LIMIT:
        raise OllamaControlError("ollama_request_limit")
    request = json_object(raw)
    options = request.get("options")
    if request.get("model") != tag or not isinstance(options, dict):
        raise OllamaControlError("ollama_controlled_payload")
    if endpoint == "/api/chat":
        _check_chat(request, options)
        request["truncate"] = False
        request["shift"] = False
    else:
        texts = request.get("input")
        if (
            request.keys() != {"model", "input", "truncate", "options"}
            or request["truncate"] is not False
            or options.keys() != {"num_ctx"}
            or not isinstance(texts, list)
            or not texts
            or not all(isinstance(text, str) and text for text in texts)
        ):
            raise OllamaControlError("ollama_controlled_payload")
    if type(options["num_ctx"]) is not int or options["num_ctx"] <= 0:
        raise OllamaControlError("ollama_controlled_payload")
    request["model"] = alias
    result = _json_bytes(request)
    if len(result) > _REQUEST_LIMIT:
        raise OllamaControlError("ollama_request_limit")
    return result


def _check_chat(request: dict[str, object], options: dict[str, object]) -> None:
    messages = request.get("messages")
    think = request.get("think")
    if (
        request.keys() != {"model", "messages", "format", "think", "stream", "options"}
        or request["stream"] is not False
        or not isinstance(request["format"], dict)
        or (type(think) is not bool and think not in ("low", "medium", "high"))
        or options.keys() != {"num_ctx", "num_predict", "temperature"}
        or type(options["num_predict"]) is not int
        or options["num_predict"] <= 0
        or type(options["temperature"]) is not int
        or options["temperature"] != 0
        or not isinstance(messages, list)
        or len(messages) != 2
    ):
        raise OllamaControlError("ollama_controlled_payload")
    system, user = messages
    if (
        not isinstance(system, dict)
        or system.keys() != {"role", "content"}
        or system["role"] != "system"
        or not isinstance(system["content"], str)
        or not isinstance(user, dict)
        or user.keys() not in ({"role", "content"}, {"role", "content", "images"})
        or user["role"] != "user"
        or not isinstance(user["content"], str)
    ):
        raise OllamaControlError("ollama_controlled_payload")
    images = user.get("images")
    if "images" in user and (
        not isinstance(images, list)
        or len(images) != 1
        or not isinstance(images[0], str)
        or not images[0]
    ):
        raise OllamaControlError("ollama_controlled_payload")


_DURATION_FIELDS = {"total_duration", "load_duration", "prompt_eval_count"}
_CHAT_METRICS = _DURATION_FIELDS | {"prompt_eval_duration", "eval_count", "eval_duration"}


def _terminal_response(
    answer: dict[str, object], endpoint: _Endpoint, alias: str, tag: str
) -> bytes:
    if answer.get("model") != alias:
        raise OllamaControlError("ollama_response_identity")
    metrics = _CHAT_METRICS if endpoint == "/api/chat" else _DURATION_FIELDS
    for key in metrics & answer.keys():
        value = answer[key]
        if type(value) is not int or value < 0:
            raise OllamaControlError("ollama_response_metrics")
    if endpoint == "/api/chat":
        message = answer.get("message")
        if (
            answer.keys() - (metrics | {"model", "created_at", "message", "done", "done_reason"})
            or ("created_at" in answer and not isinstance(answer["created_at"], str))
            or answer.get("done") is not True
            or answer.get("done_reason") != "stop"
            or not isinstance(message, dict)
            or message.keys() - {"role", "content", "thinking", "tool_calls"}
            or message.get("role") != "assistant"
            or not isinstance(message.get("content"), str)
            or message.get("tool_calls") not in (None, [])
            or ("thinking" in message and not isinstance(message["thinking"], str))
        ):
            raise OllamaControlError("ollama_chat_incomplete")
        message.pop("thinking", None)
    else:
        vectors = answer.get("embeddings")
        if (
            answer.keys() - (metrics | {"model", "embeddings"})
            or not isinstance(vectors, list)
            or not vectors
            or not all(
                isinstance(vector, list)
                and vector
                and all(type(value) in (int, float) for value in vector)
                for vector in vectors
            )
        ):
            raise OllamaControlError("ollama_embedding_incomplete")
    answer["model"] = tag
    return _json_bytes(answer)


def _json_bytes(value: dict[str, object]) -> bytes:
    try:
        return json.dumps(value, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode(
            "ascii"
        )
    except (ValueError, RecursionError):
        raise OllamaControlError("ollama_json_invalid") from None

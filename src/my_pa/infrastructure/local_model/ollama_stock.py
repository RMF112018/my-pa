"""Observed identities for the owner's existing private stock Ollama service."""

from __future__ import annotations

import math
import re
import socket
import ssl
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum, auto
from http.client import HTTPConnection, HTTPException, HTTPResponse, IncompleteRead
from ipaddress import IPv6Address, ip_address, ip_network
from threading import Lock, Timer
from time import monotonic
from typing import Final, Literal, NoReturn, cast
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import OpenerDirector, Request

from my_pa.contracts.local_model import LocalModelBadOutput, LocalModelUnavailable
from my_pa.domain.modeling.local_model_policy import _NONLOCAL, _TAG, _TOKEN, QualifiedModel
from my_pa.infrastructure.local_model.ollama import (
    _ROUTED_MAX_REQUEST_BYTES,
    _ROUTED_MAX_RESPONSE_BYTES,
    _check_routed_origin,
    _json_wire_bytes,
    _strict_object,
)

_PRIVATE_NETWORKS: Final = tuple(
    ip_network(network)
    for network in ("10.0.0.0/8", "100.64.0.0/10", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
)
_VERSION: Final = re.compile(r"([0-9]{1,5})\.([0-9]{1,5})\.([0-9]{1,5})")


@dataclass(frozen=True, slots=True)
class StockModelPin:
    """Locally observed stock identity, with no role qualification claim."""

    tag: str
    digest: str
    quantization: str
    runtime: str

    def __post_init__(self) -> None:
        if (
            _TAG.fullmatch(self.tag) is None
            or _NONLOCAL.search(self.tag) is not None
            or re.fullmatch(r"[0-9a-f]{64}", self.digest) is None
            or _TOKEN.fullmatch(self.quantization) is None
            or _VERSION.fullmatch(self.runtime) is None
        ):
            raise ValueError("stock_ollama_model_pin_invalid")


class _SubmissionState(Enum):
    NOT_SUBMITTED = auto()
    POSSIBLY_SUBMITTED = auto()
    TERMINAL = auto()


@dataclass(slots=True)
class _StockSubmission:
    tag: str
    state: _SubmissionState = _SubmissionState.NOT_SUBMITTED


class StockOllamaTransport:
    """Use an owner-configured origin inside the existing approved private boundary.

    Identity is observed through supported stock APIs before and after each exchange.
    This does not prove which artifact executed the request. The configured origin
    must be the approved service, and dispatch never follows redirects or proxies.
    Use one shared instance for a consumer. After an uncertain submission, only the
    affected model route in this instance is paused pending owner reconciliation.
    """

    def __init__(
        self,
        *,
        origin: str,
        opener: OpenerDirector | None = None,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        _check_routed_origin(origin)
        parsed = urlsplit(origin)
        try:
            address = ip_address(parsed.hostname or "")
        except ValueError:
            raise ValueError("stock Ollama requires a private IP origin") from None
        if isinstance(address, IPv6Address) and address.scope_id is not None:
            raise ValueError("stock Ollama requires an unscoped private IP origin")
        if not (address.is_loopback or any(address in network for network in _PRIVATE_NETWORKS)):
            raise ValueError("stock Ollama requires a private IP origin")
        self._origin = origin.rstrip("/")
        self._host = str(address)
        self._tls = ssl.create_default_context() if parsed.scheme == "https" else None
        self._port = parsed.port or (443 if self._tls is not None else 80)
        self._opener = opener
        self._clock = clock
        self._exchange_lock = Lock()
        self._uncertain_models: set[str] = set()
        self._submission: ContextVar[_StockSubmission | None] = ContextVar(
            "stock_ollama_submission", default=None
        )

    @property
    def origin(self) -> str:
        return self._origin

    @contextmanager
    def _track_chat_submission(self, tag: str) -> Iterator[_StockSubmission]:
        """Keep the disposition local to one durable chat attempt."""
        if self._submission.get() is not None:
            raise LocalModelUnavailable("stock_ollama_nested_submission")
        submission = _StockSubmission(tag)
        token = self._submission.set(submission)
        try:
            yield submission
        finally:
            self._submission.reset(token)

    def _exchange(
        self,
        endpoint: Literal["/api/chat", "/api/embed"],
        payload: dict[str, object],
        selected: QualifiedModel,
        deadline: float,
        authorize_dispatch: Callable[[], bool] | None = None,
    ) -> dict[str, object]:
        try:
            model = StockModelPin(
                selected.model.tag,
                selected.model.digest,
                selected.model.quantization,
                selected.qualification.runtime,
            )
        except ValueError:
            raise LocalModelUnavailable("stock_ollama_runtime_mismatch") from None
        return self._exchange_observed(
            endpoint, payload, model, deadline, authorize_dispatch=authorize_dispatch
        )

    def _exchange_observed(
        self,
        endpoint: Literal["/api/chat", "/api/embed"],
        payload: dict[str, object],
        model: StockModelPin,
        deadline: float,
        *,
        authorize_dispatch: Callable[[], bool] | None = None,
    ) -> dict[str, object]:
        tag = model.tag
        if endpoint not in ("/api/chat", "/api/embed") or payload.get("model") != tag:
            raise LocalModelUnavailable("stock_ollama_request_mismatch")
        if not self._exchange_lock.acquire(blocking=False):
            raise LocalModelUnavailable("stock_ollama_busy")
        submission = self._submission.get()
        try:
            if submission is not None and (
                endpoint != "/api/chat"
                or submission.tag != tag
                or submission.state is not _SubmissionState.NOT_SUBMITTED
            ):
                raise LocalModelUnavailable("stock_ollama_submission_mismatch")
            if tag in self._uncertain_models:
                raise LocalModelUnavailable("stock_ollama_execution_uncertain")
            wire = dict(payload, truncate=False)
            if endpoint == "/api/chat":
                wire["shift"] = False
            data = _json_wire_bytes(wire, "routed_request_invalid")
            if len(data) > _ROUTED_MAX_REQUEST_BYTES:
                raise LocalModelBadOutput("routed_input_bound")
            self._observe(model, deadline)
            answer = self._request(
                endpoint,
                deadline,
                data=data,
                submitted_tag=tag,
                authorize_dispatch=authorize_dispatch,
                submission=submission,
            )
            if answer.get("model") != tag or not _local(answer):
                raise LocalModelUnavailable("stock_ollama_identity_mismatch")
            if submission is not None:
                # A fully framed, matching nonstreaming chat completion ends
                # this exchange. Output grading and the postflight probe can fail
                # independently of whether the backend request is still running.
                if answer.get("done") is not True:
                    raise LocalModelUnavailable("stock_ollama_execution_uncertain")
                submission.state = _SubmissionState.TERMINAL
            self._observe(model, deadline)
            return answer
        finally:
            if submission is not None and submission.state is _SubmissionState.POSSIBLY_SUBMITTED:
                self._uncertain_models.add(tag)
            self._exchange_lock.release()

    def _observe(self, expected: StockModelPin, deadline: float) -> None:
        version = self._request("/api/version", deadline).get("version")
        release = _VERSION.fullmatch(version) if isinstance(version, str) else None
        if (
            release is None
            or tuple(map(int, release.groups())) < (0, 24, 0)
            or version != expected.runtime
        ):
            raise LocalModelUnavailable("stock_ollama_runtime_mismatch")
        cloud = self._request("/api/status", deadline).get("cloud")
        if not isinstance(cloud, dict) or cloud.get("disabled") is not True:
            raise LocalModelUnavailable("stock_ollama_cloud_status_unverified")
        models = self._request("/api/tags", deadline).get("models")
        if not isinstance(models, list):
            raise LocalModelBadOutput("stock_ollama_inventory_invalid")
        matches = [
            model
            for model in models
            if isinstance(model, dict) and model.get("name") == expected.tag
        ]
        if len(matches) != 1:
            raise LocalModelUnavailable("stock_ollama_identity_mismatch")
        observed = matches[0]
        details = observed.get("details")
        quantization = details.get("quantization_level") if isinstance(details, dict) else None
        if (
            observed.get("model") != expected.tag
            or observed.get("digest") != expected.digest
            or not isinstance(quantization, str)
            or quantization.lower() != expected.quantization
            or not _local(observed)
        ):
            raise LocalModelUnavailable("stock_ollama_identity_mismatch")

    def _remaining(self, deadline: float) -> float:
        seconds = deadline - self._clock()
        if not math.isfinite(seconds) or seconds <= 0:
            raise LocalModelUnavailable("routed_deadline")
        return seconds

    @contextmanager
    def _open(
        self,
        endpoint: str,
        deadline: float,
        data: bytes | None,
        before_dispatch: Callable[[], None],
    ) -> Iterator[HTTPResponse]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self._opener is not None:
            request = Request(self._origin + endpoint, data=data, headers=headers)  # noqa: S310
            before_dispatch()
            with self._opener.open(request, timeout=self._remaining(deadline)) as response:
                yield cast(HTTPResponse, response)
            return

        # A numeric owner address avoids DNS and HTTPConnection never dispatches
        # through environment proxies or follows redirects. A socket timeout is
        # per operation, so shut down this connection at the full exchange deadline.
        host, port = self._host, self._port
        with socket.create_connection((host, port), timeout=self._remaining(deadline)) as raw:
            transport = (
                self._tls.wrap_socket(raw, server_hostname=host, do_handshake_on_connect=False)
                if self._tls is not None
                else raw
            )
            with transport:
                connection = HTTPConnection(host, port)
                connection.sock = transport
                timer = Timer(self._remaining(deadline), _shutdown, (transport,))
                timer.daemon = True
                timer.start()
                try:
                    if isinstance(transport, ssl.SSLSocket):
                        transport.do_handshake()
                    before_dispatch()
                    connection.request(
                        "GET" if data is None else "POST", endpoint, body=data, headers=headers
                    )
                    with connection.getresponse() as response:
                        yield response
                finally:
                    timer.cancel()
                    connection.close()

    def _request(
        self,
        endpoint: str,
        deadline: float,
        *,
        data: bytes | None = None,
        submitted_tag: str | None = None,
        authorize_dispatch: Callable[[], bool] | None = None,
        submission: _StockSubmission | None = None,
    ) -> dict[str, object]:
        potentially_submitted = False

        def before_dispatch() -> None:
            nonlocal potentially_submitted
            if authorize_dispatch is not None:
                try:
                    authorized = authorize_dispatch()
                except Exception:
                    authorized = False
                if authorized is not True:
                    raise LocalModelUnavailable("stock_ollama_authority_unverified")
            self._remaining(deadline)
            potentially_submitted = submitted_tag is not None
            if submission is not None:
                submission.state = _SubmissionState.POSSIBLY_SUBMITTED

        try:
            with self._open(endpoint, deadline, data, before_dispatch) as response:
                if response.status != 200:
                    raise HTTPError(
                        self._origin + endpoint, response.status, "", response.headers, None
                    )
                chunks: list[bytes] = []
                total = 0
                while total <= _ROUTED_MAX_RESPONSE_BYTES:
                    self._remaining(deadline)
                    block = response.read1(min(65_536, _ROUTED_MAX_RESPONSE_BYTES + 1 - total))
                    if not block:
                        pending = getattr(response, "length", None)
                        if pending is not None and pending > 0:
                            raise IncompleteRead(b"", pending)
                        break
                    total += len(block)
                    chunks.append(block)
                self._remaining(deadline)
                if total > _ROUTED_MAX_RESPONSE_BYTES:
                    raise LocalModelBadOutput("routed_response_bound")
        except HTTPError as error:
            error.close()
            if error.code >= 500 and potentially_submitted and submitted_tag is not None:
                self._mark_uncertain(submitted_tag)
            raise LocalModelUnavailable("stock_ollama_http_error") from None
        except (
            LocalModelUnavailable,
            LocalModelBadOutput,
            URLError,
            HTTPException,
            OSError,
        ) as error:
            if potentially_submitted and submitted_tag is not None:
                self._mark_uncertain(submitted_tag)
            if isinstance(error, (LocalModelUnavailable, LocalModelBadOutput)):
                raise
            raise LocalModelUnavailable("stock_ollama_transport_unavailable") from None
        return _strict_object(b"".join(chunks), "routed_response_invalid")

    def _mark_uncertain(self, tag: str) -> NoReturn:
        self._uncertain_models.add(tag)
        raise LocalModelUnavailable("stock_ollama_execution_uncertain") from None


def _local(outcome: dict[str, object]) -> bool:
    return outcome.get("remote_host", "") == "" and outcome.get("remote_model", "") == ""


def _shutdown(transport: socket.socket) -> None:
    with suppress(OSError):
        transport.shutdown(socket.SHUT_RDWR)

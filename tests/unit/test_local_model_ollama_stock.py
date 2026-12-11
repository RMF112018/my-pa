"""Test the opt-in stock Ollama typed route against in-process HTTP fixtures."""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import replace
from http.client import HTTPResponse
from io import BytesIO
from socket import socketpair
from threading import Thread
from time import monotonic, sleep
from typing import cast
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import OpenerDirector, Request

import pytest

from my_pa.application.local_model_execution import CitedVerdict
from my_pa.bootstrap.stock_local_model import run_stock_advisory_review
from my_pa.contracts.local_model import (
    EmbedRequest,
    LocalModelBadOutput,
    LocalModelUnavailable,
    RoutedEmbedRequest,
    RoutedModelProvenance,
    RoutedOutputContract,
)
from my_pa.domain.modeling.local_model_evidence import EvidenceCitation
from my_pa.domain.modeling.local_model_policy import Role, RouteRequest, Task
from my_pa.domain.modeling.local_model_reconciliation import Disposition, Verdict
from my_pa.infrastructure.local_model.ollama import OllamaLocalModel
from my_pa.infrastructure.local_model.ollama_stock import StockOllamaTransport
from tests.contract.test_local_model_execution import _Owner, _plan, _policy, _unit
from tests.unit.test_local_model_typed_adapter import (
    _AUTH,
    _EMBEDDER,
    _JUDGE,
    _REVIEWER,
    _RUNTIME,
    _SCHEMA,
    _accepts,
    _Clock,
    _config,
    _judge,
    _PinnedExchange,
    _response,
    _routed,
)

_ORIGIN = "http://100.101.102.103:11434"


class _Response(BytesIO):
    status = 200


class _StockHTTP:
    def __init__(self) -> None:
        self.clock = _Clock()
        self.calls: list[tuple[str, str, object]] = []
        self.inventory_reads = 0
        self.bad_metadata: str | None = None
        self.done_reason = "stop"
        self.chat_json = '{"status":"observed","ref":"ref:bound"}'
        self.post_error: Exception | None = None
        self.slow_read = False

    def open(self, request: Request, *, timeout: float) -> BytesIO:
        assert request.full_url.startswith(_ORIGIN + "/")
        assert 0 < timeout < 1.0
        path = urlsplit(request.full_url).path
        data = None if request.data is None else json.loads(request.data)
        self.calls.append((request.get_method(), path, data))
        if request.get_method() == "POST":
            if self.post_error is not None:
                raise self.post_error
            if path == "/api/chat":
                answer = json.loads(_response(data["model"], self.chat_json))
                answer["done_reason"] = self.done_reason
                if self.slow_read:
                    self.clock.now = 11.0
                return _Response(json.dumps(answer).encode())
            assert path == "/api/embed"
            return _Response(json.dumps({"model": _EMBEDDER.tag, "embeddings": [[3, 4]]}).encode())
        assert data is None
        if path == "/api/version":
            version = "0.23.1" if self.bad_metadata == "old_runtime" else _RUNTIME
            return _Response(json.dumps({"version": version}).encode())
        if path == "/api/status":
            cloud = {"cloud": {"disabled": self.bad_metadata != "cloud_enabled"}}
            return _Response(json.dumps(cloud).encode())
        assert path == "/api/tags"
        self.inventory_reads += 1
        models = [
            {
                "name": model.tag,
                "model": model.tag,
                "digest": model.digest,
                "details": {"quantization_level": "Q4"},
            }
            for model in (_EMBEDDER, _JUDGE, _REVIEWER)
        ]
        match self.bad_metadata:
            case "remote_tag":
                models[1]["remote_host"] = "https://example.invalid"
            case "duplicate":
                models.append(models[1])
            case "wrong_quantization":
                models[1]["details"] = {"quantization_level": "Q8"}
            case "after_digest_drift" if self.inventory_reads > 1:
                models[1]["digest"] = "0" * 64
        return _Response(json.dumps({"models": models}).encode())


def _stock(task: Task, http: _StockHTTP) -> tuple[OllamaLocalModel, RouteRequest]:
    policy, route = _config(task)
    stock = StockOllamaTransport(
        origin=_ORIGIN, opener=cast(OpenerDirector, http), clock=http.clock
    )
    local_model = OllamaLocalModel(
        base_url=_ORIGIN,
        embed_model=_EMBEDDER.tag,
        judge_model=_JUDGE.tag,
        timeout_s=3.0,
        routed_policy=policy,
        routed_outputs={
            route.profile: RoutedOutputContract("wire-v1", "validator-v1", _SCHEMA, _accepts)
        },
        stock_transport=stock,
        clock=http.clock,
    )
    return local_model, route


def test_stock_observes_both_sides_of_typed_exchange_and_keeps_roles_distinct() -> None:
    http = _StockHTTP()
    adapter, route = _stock(Task.SUBSTANTIVE_JUDGMENT, http)
    primary = adapter.judge_routed(_judge(route), current_authorization_sha256=_AUTH)
    reviewer = adapter.judge_routed(
        _judge(route, Role.INDEPENDENT), current_authorization_sha256=_AUTH
    )
    observations = ["/api/version", "/api/status", "/api/tags"]
    assert [path for _, path, _ in http.calls] == [*observations, "/api/chat", *observations] * 2
    assert primary.provenance is reviewer.provenance is RoutedModelProvenance.STOCK_OBSERVED
    assert primary.qualification.model_digest == _JUDGE.digest
    assert reviewer.qualification.model_digest == _REVIEWER.digest
    assert reviewer.qualification.role is Role.INDEPENDENT
    assert reviewer.result.output == {"status": "observed", "ref": "ref:bound"}
    assert reviewer.result.runtime_version == _RUNTIME
    assert http.calls[3][2] == {
        "model": _JUDGE.tag,
        "messages": [
            {"role": "system", "content": "fixture"},
            {"role": "user", "content": "bound source"},
        ],
        "format": _SCHEMA,
        "think": False,
        "stream": False,
        "truncate": False,
        "shift": False,
        "options": {"temperature": 0, "num_ctx": 512, "num_predict": 64},
    }
    assert isinstance(http.calls[10][2], dict) and http.calls[10][2]["model"] == _REVIEWER.tag


def test_stock_embedding_preserves_incumbent_and_rejects_untyped_calls() -> None:
    http = _StockHTTP()
    adapter, route = _stock(Task.EMBEDDING, http)
    assert not adapter.available()
    with pytest.raises(LocalModelUnavailable, match="stock_ollama_requires_typed_request"):
        adapter.embed(EmbedRequest(("synthetic fixture",), "test"))
    assert not http.calls
    answer = adapter.embed_routed(
        RoutedEmbedRequest(route, _AUTH, 11.0, ("synthetic fixture",)),
        current_authorization_sha256=_AUTH,
    )
    assert answer.provenance is RoutedModelProvenance.STOCK_OBSERVED
    assert answer.result.vectors == ((0.6, 0.8),)
    assert answer.result.truncated == (False,)
    assert answer.qualification.model_digest == _EMBEDDER.digest
    assert http.calls[3] == (
        "POST",
        "/api/embed",
        {
            "model": _EMBEDDER.tag,
            "input": ["synthetic fixture"],
            "truncate": False,
            "options": {"num_ctx": 512},
        },
    )


def test_strict_route_explicitly_reports_attested_provenance() -> None:
    adapter, route = _routed(Task.SUBSTANTIVE_JUDGMENT, _PinnedExchange())
    result = adapter.judge_routed(_judge(route), current_authorization_sha256=_AUTH)
    assert result.provenance is RoutedModelProvenance.ATTESTED


@pytest.mark.parametrize(
    ("drift", "reason"),
    [
        ("old_runtime", "stock_ollama_runtime_mismatch"),
        ("cloud_enabled", "stock_ollama_cloud_status_unverified"),
        ("remote_tag", "stock_ollama_identity_mismatch"),
        ("duplicate", "stock_ollama_identity_mismatch"),
        ("wrong_quantization", "stock_ollama_identity_mismatch"),
    ],
)
def test_stock_denies_invalid_observation_before_post(drift: str, reason: str) -> None:
    http = _StockHTTP()
    http.bad_metadata = drift
    adapter, route = _stock(Task.SUBSTANTIVE_JUDGMENT, http)
    with pytest.raises(LocalModelUnavailable, match=reason):
        adapter.judge_routed(_judge(route), current_authorization_sha256=_AUTH)
    assert all(method == "GET" for method, _, _ in http.calls)


def test_stock_also_discards_output_on_post_exchange_identity_drift() -> None:
    http = _StockHTTP()
    http.bad_metadata = "after_digest_drift"
    adapter, route = _stock(Task.SUBSTANTIVE_JUDGMENT, http)
    with pytest.raises(LocalModelUnavailable, match="stock_ollama_identity_mismatch"):
        adapter.judge_routed(_judge(route), current_authorization_sha256=_AUTH)
    assert http.inventory_reads == 2
    assert sum(method == "POST" for method, _, _ in http.calls) == 1


@pytest.mark.parametrize("failure", ["socket_timeout", "deadline", "server_error"])
def test_stock_pauses_affected_model_after_ambiguous_post(failure: str) -> None:
    http = _StockHTTP()
    if failure == "socket_timeout":
        http.post_error = URLError(TimeoutError())
    elif failure == "server_error":
        http.post_error = HTTPError(
            _ORIGIN + "/api/chat", 500, "synthetic fixture", hdrs=None, fp=None
        )
    else:
        http.slow_read = True
    adapter, route = _stock(Task.SUBSTANTIVE_JUDGMENT, http)
    with pytest.raises(LocalModelUnavailable, match="stock_ollama_execution_uncertain"):
        adapter.judge_routed(_judge(route), current_authorization_sha256=_AUTH)
    http.post_error = None
    http.clock.now = 10.0
    http.slow_read = False
    with pytest.raises(LocalModelUnavailable, match="stock_ollama_execution_uncertain"):
        adapter.judge_routed(_judge(route), current_authorization_sha256=_AUTH)
    assert len(http.calls) == 4
    reviewer = adapter.judge_routed(
        _judge(route, Role.INDEPENDENT), current_authorization_sha256=_AUTH
    )
    assert reviewer.provenance is RoutedModelProvenance.STOCK_OBSERVED


@pytest.mark.parametrize("failure", ["length", "citation"])
def test_stock_still_requires_complete_validated_evidence_output(failure: str) -> None:
    http = _StockHTTP()
    if failure == "length":
        http.done_reason = "length"
    else:
        http.chat_json = '{"status":"observed","ref":"ref:invented"}'
    adapter, route = _stock(Task.SUBSTANTIVE_JUDGMENT, http)
    with pytest.raises(LocalModelBadOutput):
        adapter.judge_routed(_judge(route), current_authorization_sha256=_AUTH)
    assert sum(method == "POST" for method, _, _ in http.calls) == 1


def test_stock_checks_rights_and_deadline_before_network() -> None:
    http = _StockHTTP()
    adapter, route = _stock(Task.SUBSTANTIVE_JUDGMENT, http)
    with pytest.raises(LocalModelUnavailable, match="routed_authority_unverified"):
        adapter.judge_routed(_judge(route), current_authorization_sha256="0" * 64)
    with pytest.raises(LocalModelUnavailable, match="routed_deadline"):
        adapter.judge_routed(
            replace(_judge(route), deadline=http.clock.now), current_authorization_sha256=_AUTH
        )
    assert not http.calls


@pytest.mark.parametrize(
    "origin",
    [
        "https://192.0.2.1:11434",
        "http://0.0.0.0:11434",
        "http://127.0.0.1:11434/elsewhere",
        "http://fixture@127.0.0.1:11434",
        "http://owner-runtime.invalid:11434",
        "http://[fe80::1]:11434",
    ],
)
def test_stock_refuses_origin_outside_the_private_fixed_address_contract(origin: str) -> None:
    with pytest.raises(ValueError):
        StockOllamaTransport(origin=origin)


_CONTRACT = RoutedOutputContract(
    "schema-v1",
    "validator-v1",
    {
        "type": "object",
        "properties": {
            "verdict": {"enum": ["affirmed", "refuted"]},
            "quote": {"type": "string", "maxLength": 30},
        },
        "additionalProperties": False,
        "required": ["verdict", "quote"],
    },
    lambda _request, output: (
        set(output) == {"verdict", "quote"}
        and output["verdict"] in ("affirmed", "refuted")
        and isinstance(output["quote"], str)
        and len(output["quote"]) <= 30
    ),
)


class _TruncatedSocket:
    def __init__(self, body: bytes) -> None:
        head = f"HTTP/1.1 200 OK\r\nContent-Length: {len(body) + 16}\r\n\r\n"
        self.stream = BytesIO(head.encode() + body)

    def makefile(self, mode: str) -> BytesIO:
        assert mode == "rb"
        return self.stream


class _StockServer:
    def __init__(self, owner: _Owner, failure: str | None) -> None:
        self.owner = owner
        self.failure = failure
        self.posts: list[dict[str, object]] = []
        self.reservations = 0

    @contextmanager
    def reserve(self, deadline: float) -> Iterator[None]:
        assert deadline > 0 and self.reservations == 0
        self.reservations += 1
        try:
            yield
        finally:
            self.reservations -= 1

    def open(self, request: Request, timeout: float) -> _Response | HTTPResponse:
        assert self.reservations == 1 and timeout > 0
        path = request.selector
        if path == "/api/version":
            result: dict[str, object] = {"version": "0.24.0"}
        elif path == "/api/status":
            result = {"cloud": {"disabled": True}}
        elif path == "/api/tags":
            if self.failure == "revoked_before_post":
                self.owner.current = None
            result = {
                "models": [
                    {
                        "name": model.tag,
                        "model": model.tag,
                        "digest": model.digest,
                        "details": {"quantization_level": model.quantization},
                    }
                    for model in _policy().allowed_models.values()
                ]
            }
        else:
            assert path == "/api/chat" and request.data is not None
            body = json.loads(request.data)
            self.posts.append(body)
            if self.failure == "timeout":
                raise TimeoutError("synthetic submitted response interrupted")
            if self.failure == "revoked":
                self.owner.current = None
            primary = body["model"] == "primary:v1"
            result = {
                "model": body["model"],
                "done": True,
                "done_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": json.dumps(
                        {
                            "verdict": "affirmed" if primary else "refuted",
                            "quote": "tampered"
                            if not primary and self.failure == "citation"
                            else "blocked",
                        }
                    ),
                    "thinking": "ignore-private-primary-output",
                },
            }
            if self.failure == "truncated":
                response = HTTPResponse(_TruncatedSocket(json.dumps(result).encode()))
                response.begin()
                return response
        return _Response(json.dumps(result).encode())


def _decode(output: Mapping[str, object]) -> CitedVerdict:
    quote = output["quote"]
    verdict = output["verdict"]
    assert isinstance(quote, str) and isinstance(verdict, str)
    unit = _unit("context", "v1", b"blocked by inspection")
    return CitedVerdict(
        "claim", Verdict(verdict), (EvidenceCitation("context", unit.identity, 0, 7, quote),)
    )


def _run(failure: str | None = None) -> tuple[_StockServer, Disposition]:
    owner = _Owner()
    assert owner.current is not None
    policy = _policy()
    plan = _plan(owner.current)
    server = _StockServer(owner, failure)
    adapter = OllamaLocalModel(
        base_url=_ORIGIN,
        embed_model=policy.incumbent_embedding_tag,
        judge_model=policy.incumbent_primary_tag,
        timeout_s=2.0,
        routed_policy=policy,
        routed_outputs={plan.route.profile: _CONTRACT},
        stock_transport=StockOllamaTransport(origin=_ORIGIN, opener=cast(OpenerDirector, server)),
    )
    result = run_stock_advisory_review(
        plan,
        policy,
        adapter,
        read_current_source=owner.read,
        decode=_decode,
        reserve_batch=server.reserve,
    )
    assert server.reservations == 0
    assert "blocked by inspection" not in repr(result)
    assert not owner.receipts
    return server, result.disposition


def test_stock_advisory_review_routes_blind_independent_roles_and_reconciles() -> None:
    server, result = _run()
    assert result is Disposition.CONFLICT
    first, second = server.posts
    assert (first["model"], second["model"]) == ("primary:v1", "review:v1")
    first_messages = cast(list[dict[str, str]], first["messages"])
    second_messages = cast(list[dict[str, str]], second["messages"])
    assert first_messages[0] != second_messages[0]
    assert first_messages[1] == second_messages[1]
    assert "ignore-private-primary-output" not in json.dumps(second)


def test_stock_advisory_review_stops_the_batch_after_possible_submit() -> None:
    server, result = _run("timeout")
    assert (len(server.posts), result) == (1, Disposition.UNAVAILABLE)


def test_stock_advisory_review_refuses_premature_eof_with_valid_json() -> None:
    server, result = _run("truncated")
    assert (len(server.posts), result) == (1, Disposition.UNAVAILABLE)


def test_stock_advisory_review_refuses_payload_on_preflight_source_revocation() -> None:
    server, result = _run("revoked_before_post")
    assert (len(server.posts), result) == (0, Disposition.STALE)


def test_stock_advisory_review_withholds_model_output_after_source_revocation() -> None:
    server, result = _run("revoked")
    assert (len(server.posts), result) == (1, Disposition.STALE)


def test_stock_advisory_review_does_not_seal_false_evidence() -> None:
    server, result = _run("citation")
    assert (len(server.posts), result) == (2, Disposition.ONE_SIDED)


def test_stock_absolute_deadline_interrupts_trickling_http_headers() -> None:
    stock = StockOllamaTransport(origin="http://127.0.0.1:18970")
    client, server = socketpair()

    def serve() -> None:
        with server, suppress(OSError):
            server.recv(4096)
            server.sendall(b"HTTP/1.1 200 OK\r\nX-Slow: ")
            for _ in range(200):
                sleep(0.01)
                server.sendall(b"x")

    thread = Thread(target=serve, daemon=True)
    thread.start()
    with patch("socket.create_connection", return_value=client):
        started = monotonic()
        with pytest.raises(LocalModelUnavailable, match="stock_ollama_execution_uncertain"):
            stock._request("/api/chat", started + 0.15, data=b"{}", submitted_tag="fixture:1")
        elapsed = monotonic() - started
    thread.join(timeout=1)
    assert elapsed < 1
    assert not thread.is_alive()
    assert stock._uncertain_models == {"fixture:1"}

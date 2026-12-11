"""Controlled serving checks with only synthetic stores and in-memory TLS peers."""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import ssl
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Barrier
from typing import Literal, cast

import pytest

from my_pa.contracts.local_model import RoutedJudgeRequest, RoutedOutputContract
from my_pa.domain.common.classification import Classification
from my_pa.domain.modeling.local_model_policy import (
    Authority,
    Modality,
    Mode,
    Model,
    ModelState,
    ObservedModel,
    ProfileKey,
    Qualification,
    Role,
    RoutePolicy,
    RouteRequest,
    SourceKind,
    SourceScope,
    Task,
    TaskProfile,
    Think,
)
from my_pa.infrastructure.local_model import ollama_artifacts, ollama_controlled
from my_pa.infrastructure.local_model.ollama import (
    OllamaLocalModel,
    OllamaServingIdentity,
    PinOllamaModel,
)
from my_pa.infrastructure.local_model.ollama_artifacts import OllamaControlError
from my_pa.infrastructure.local_model.ollama_controlled import ControlledOllama, OllamaHostLease

_ORIGIN = "https://synthetic.invalid:8443"
_ADDRESS = "192.168.42.18"
_TAG = "fixture:1b"
_ALIAS = _TAG + ":local"
_CERT = b"synthetic TLS certificate bytes"
_FINGERPRINT = hashlib.sha256(_CERT).hexdigest()


def _wire(value: object) -> bytes:
    return json.dumps(value, separators=(",", ":")).encode()


@dataclass
class _Fixture:
    root: Path
    manifest: Path
    content: dict[str, object]
    weight: Path
    lease: OllamaHostLease

    def store_manifest(self) -> None:
        raw = _wire(self.content)
        self.manifest.write_bytes(raw)
        self.lease = replace(self.lease, model_digest=hashlib.sha256(raw).hexdigest())


def _descriptor(root: Path, data: bytes, media: str) -> dict[str, object]:
    digest = hashlib.sha256(data).hexdigest()
    (root / "blobs" / f"sha256-{digest}").write_bytes(data)
    return {"mediaType": media, "size": len(data), "digest": "sha256:" + digest}


@pytest.fixture
def fixture_store(tmp_path: Path) -> _Fixture:
    root = tmp_path.resolve() / "physical-models"
    (root / "blobs").mkdir(parents=True)
    manifest = root / "manifests" / "registry.ollama.ai" / "library" / "fixture" / "1b"
    manifest.parent.mkdir(parents=True)
    model = _descriptor(root, b"synthetic weight bytes", "application/vnd.ollama.image.model")
    config = _descriptor(
        root, b'{"model_format":"gguf"}', "application/vnd.docker.container.image.v1+json"
    )
    license_layer = _descriptor(root, b"synthetic license", "application/vnd.ollama.image.license")
    value = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.docker.distribution.manifest.v2+json",
        "config": config,
        "layers": [model, license_layer],
    }
    weight = root / "blobs" / str(model["digest"]).replace(":", "-")
    lease = OllamaHostLease(
        _ORIGIN,
        _ADDRESS,
        _FINGERPRINT,
        root,
        _TAG,
        "0" * 64,
        "1" * 64,
        time.monotonic() + 90,
        True,
        True,
        True,
    )
    fixture = _Fixture(root, manifest, value, weight, lease)
    fixture.store_manifest()
    return fixture


@pytest.fixture
def simulated_read_only(monkeypatch: pytest.MonkeyPatch) -> None:
    def accept_ro(_: int) -> None:
        pass

    monkeypatch.setattr(ollama_artifacts, "_read_only", accept_ro)


@dataclass
class _Reply:
    body: bytes
    cert: bytes = _CERT
    headers: bytes | None = None
    stall: bool = False


class _Writer:
    def __init__(self, reply: _Reply, requests: list[bytearray]) -> None:
        self.reply = reply
        self.requests = requests
        self.contents = bytearray()
        self.transport = self

    def get_extra_info(self, name: str) -> _Writer:
        assert name == "ssl_object"
        return self

    def getpeercert(self, *, binary_form: bool) -> bytes:
        assert binary_form
        return self.reply.cert

    def write(self, value: bytes) -> None:
        self.contents.extend(value)

    async def drain(self) -> None:
        self.requests.append(self.contents)

    def abort(self) -> None:
        pass


class _Peer:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.replies: list[_Reply] = []
        self.requests: list[bytearray] = []
        self.opened = 0
        monkeypatch.setattr(asyncio, "open_connection", self._connect)

    async def _connect(
        self,
        host: str,
        port: int,
        *,
        ssl: ssl.SSLContext,
        server_hostname: str,
        ssl_handshake_timeout: float,
        limit: int,
    ) -> tuple[asyncio.StreamReader, _Writer]:
        assert (host, port, server_hostname) == (_ADDRESS, 8443, "synthetic.invalid")
        assert ssl.check_hostname and ssl_handshake_timeout > 0
        assert getattr(ssl, "keylog_filename", None) is None
        reply = self.replies[self.opened]
        self.opened += 1
        reader = asyncio.StreamReader(limit=limit)
        head = reply.headers
        if head is None:
            head = (
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json; charset=utf-8\r\n"
                + f"Content-Length: {len(reply.body)}\r\n\r\n".encode()
            )
        reader.feed_data(head + reply.body)
        if not reply.stall:
            reader.feed_eof()
        return reader, _Writer(reply, self.requests)


def _inventories(digest: str) -> list[_Reply]:
    return [
        _Reply(_wire({"cloud": {"disabled": True, "source": "env"}})),
        _Reply(_wire({"version": "0.24.0"})),
        _Reply(_wire({"models": [{"model": _TAG, "name": _TAG, "digest": digest}]})),
    ]


def _prepared(endpoint: str) -> dict[str, object]:
    if endpoint == "/api/embed":
        return {
            "model": _TAG,
            "input": ["fixture"],
            "truncate": False,
            "options": {"num_ctx": 128},
        }
    return {
        "model": _TAG,
        "messages": [
            {"role": "system", "content": "fixture"},
            {"role": "user", "content": "synthetic private input"},
        ],
        "format": {"type": "object"},
        "think": "low",
        "stream": False,
        "options": {"num_ctx": 128, "num_predict": 32, "temperature": 0},
    }


def _chat_answer() -> dict[str, object]:
    return {
        "model": _ALIAS,
        "done": True,
        "done_reason": "stop",
        "message": {"role": "assistant", "content": "{}", "thinking": "private reasoning"},
    }


class _Case:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, fixture: _Fixture) -> None:
        self.fixture = fixture
        self.peer = _Peer(monkeypatch)
        self.held = False
        self.drain_pending = False
        self.exit_dispositions: list[tuple[bool, bool]] = []
        self.released = 0
        self.prepared: dict[str, object] | None = None
        self.enter_control: Callable[[], None] | None = None
        self.exit_control: Callable[[], None] | None = None
        self.provider = ControlledOllama(
            origin=_ORIGIN,
            address=_ADDRESS,
            certificate_sha256=_FINGERPRINT,
            model_root=fixture.root,
            acquire_host_control=self._acquire,
        )

    @contextmanager
    def _acquire(
        self,
        origin: str,
        tag: str,
        model: ObservedModel,
        deadline: float,
        may_have_submitted: Callable[[], bool],
    ) -> Iterator[OllamaHostLease]:
        assert (origin, tag, model.digest) == (_ORIGIN, _TAG, self.fixture.lease.model_digest)
        assert deadline > time.monotonic()
        assert not may_have_submitted()
        if self.drain_pending:
            raise OllamaControlError("fixture_independent_drain_pending")
        if self.enter_control is not None:
            self.enter_control()
        self.held = True
        clean_exit = False
        try:
            yield self.fixture.lease
            clean_exit = True
        finally:
            self.drain_pending = may_have_submitted()
            self.exit_dispositions.append((clean_exit, self.drain_pending))
            if self.exit_control is not None:
                self.exit_control()
            self.held = False

    @property
    def protection_active(self) -> bool:
        return self.held or self.drain_pending

    def confirm_synthetic_drain(self) -> None:
        assert not self.held and self.drain_pending
        self.drain_pending = False

    @property
    def model(self) -> ObservedModel:
        return ObservedModel(self.fixture.lease.model_digest, "0.24.0", True)

    def run(
        self,
        endpoint: Literal["/api/chat", "/api/embed"] = "/api/chat",
        *,
        limit: int = 2048,
        duration: float = 4,
    ) -> bytes:
        with self.provider.prepare(
            tag=_TAG, expected=self.model, valid_until=time.monotonic() + 10
        ) as prepared:
            return self.serve(prepared, endpoint, limit=limit, duration=duration)

    def serve(
        self,
        prepared: PinOllamaModel,
        endpoint: Literal["/api/chat", "/api/embed"] = "/api/chat",
        *,
        limit: int = 2048,
        duration: float = 4,
        before_release: Callable[[], None] | None = None,
    ) -> bytes:
        expected = self.model

        def release(serving: OllamaServingIdentity) -> bytes:
            assert self.held
            assert serving == OllamaServingIdentity(_ORIGIN, expected, True)
            if before_release is not None:
                before_release()
            self.released += 1
            return _wire(self.prepared or _prepared(endpoint))

        reply = prepared(
            origin=_ORIGIN,
            endpoint=endpoint,
            tag=_TAG,
            expected=expected,
            deadline=time.monotonic() + duration,
            response_limit=limit,
            request_bytes=release,
        )
        assert reply.serving.model == expected and reply.input_complete
        return reply.raw

    def chat_ready(self) -> None:
        self.peer.replies = [*_inventories(self.model.digest), _Reply(_wire(_chat_answer()))]


@pytest.mark.usefixtures("simulated_read_only")
@pytest.mark.parametrize("endpoint", ["/api/chat", "/api/embed"])
def test_pinned_exchange_releases_once_and_uses_local_nontruncating_controls(
    monkeypatch: pytest.MonkeyPatch,
    fixture_store: _Fixture,
    endpoint: Literal["/api/chat", "/api/embed"],
) -> None:
    case = _Case(monkeypatch, fixture_store)
    answer = (
        _chat_answer() if endpoint == "/api/chat" else {"model": _ALIAS, "embeddings": [[0.1, 0.2]]}
    )
    case.peer.replies = [*_inventories(fixture_store.lease.model_digest), _Reply(_wire(answer))]
    output = case.run(endpoint)
    assert json.loads(output)["model"] == _TAG
    assert b"private reasoning" not in output
    assert case.released == 1 and not case.held
    assert case.protection_active and case.exit_dispositions == [(True, True)]
    case.confirm_synthetic_drain()
    assert not case.drain_pending
    assert [req.split(b" ")[1] for req in case.peer.requests] == [
        b"/api/status",
        b"/api/version",
        b"/api/tags",
        endpoint.encode(),
    ]
    sent = json.loads(case.peer.requests[-1].split(b"\r\n\r\n")[1])
    assert sent["model"] == _ALIAS and sent["truncate"] is False
    assert sent.get("shift") is (False if endpoint == "/api/chat" else None)
    assert "tools" not in sent


@pytest.mark.parametrize(
    "change",
    [
        {"local_egress_enforced": False},
        {"backing_store_immutable": False},
        {"listener_and_runners_bound": False},
        {"incarnation_sha256": "missing"},
        {"valid_until": 0},
        {"certificate_sha256": "0" * 64},
        {"address": "192.168.42.19"},
    ],
)
def test_unverified_host_control_never_reaches_runtime(
    monkeypatch: pytest.MonkeyPatch,
    fixture_store: _Fixture,
    change: dict[str, object],
) -> None:
    fixture_store.lease = replace(fixture_store.lease, **change)  # type: ignore[arg-type]
    case = _Case(monkeypatch, fixture_store)
    with pytest.raises(OllamaControlError, match="host_control"):
        case.run()
    assert case.released == case.peer.opened == 0


def test_writable_artifact_cannot_authorize_payload(
    monkeypatch: pytest.MonkeyPatch,
    fixture_store: _Fixture,
) -> None:
    case = _Case(monkeypatch, fixture_store)
    with pytest.raises(OllamaControlError, match="artifact_writable"):
        case.run()
    assert case.released == case.peer.opened == 0


@pytest.mark.usefixtures("simulated_read_only")
@pytest.mark.parametrize(
    "damage", ["hash", "size", "symlink", "directory", "remote", "unknown_layer", "noncanonical"]
)
def test_artifact_damage_precludes_inference(
    monkeypatch: pytest.MonkeyPatch,
    fixture_store: _Fixture,
    damage: str,
) -> None:
    if damage == "hash":
        initial = fixture_store.weight.read_bytes()
        fixture_store.weight.write_bytes(b"x" * len(initial))
    elif damage == "size":
        fixture_store.weight.write_bytes(b"x")
    elif damage == "symlink":
        target = fixture_store.weight.with_suffix(".other")
        fixture_store.weight.rename(target)
        fixture_store.weight.symlink_to(target)
    elif damage == "directory":
        fixture_store.weight.unlink()
        fixture_store.weight.mkdir()
    elif damage == "noncanonical":
        fixture_store.manifest.rename(fixture_store.manifest.with_suffix(".tmp"))
        fixture_store.manifest.with_suffix(".tmp").rename(fixture_store.manifest.with_name("1B"))
    elif damage == "remote":
        fixture_store.content["config"] = _descriptor(
            fixture_store.root,
            b'{"model_format":"gguf","REMOTE_HOST":"https://remote.invalid"}',
            "application/vnd.docker.container.image.v1+json",
        )
        fixture_store.store_manifest()
    else:
        layers = cast("list[dict[str, object]]", fixture_store.content["layers"])
        layers[1]["mediaType"] = "model/unknown"
        fixture_store.store_manifest()
    case = _Case(monkeypatch, fixture_store)
    with pytest.raises(OllamaControlError, match=r"artifact|descriptor"):
        case.run()
    assert case.released == case.peer.opened == 0


@pytest.mark.usefixtures("simulated_read_only")
@pytest.mark.parametrize(
    ("index", "bad_reply"),
    [
        (0, _Reply(b'{"cloud":{"disabled":false,"source":"none"}}')),
        (0, _Reply(b'{"cloud":{"disabled":true,"source":"invented"}}')),
        (1, _Reply(b'{"version":"0.25.0"}')),
        (2, _Reply(b'{"models":[]}')),
        (3, _Reply(b"{}", cert=b"wrong peer")),
        (3, _Reply(b"{}", headers=b"HTTP/1.1 302 Found\r\nLocation: /elsewhere\r\n\r\n")),
    ],
)
def test_preflight_or_final_tls_failure_prevents_untrusted_payload(
    monkeypatch: pytest.MonkeyPatch,
    fixture_store: _Fixture,
    index: int,
    bad_reply: _Reply,
) -> None:
    case = _Case(monkeypatch, fixture_store)
    case.peer.replies = [*_inventories(fixture_store.lease.model_digest), _Reply(b"{}")]
    case.peer.replies[index] = bad_reply
    with pytest.raises(OllamaControlError):
        case.run()
    redirect_on_post = index == 3 and bad_reply.cert == _CERT
    assert case.released == (1 if redirect_on_post else 0)
    assert all(
        req.startswith(b"GET ")
        for req in (case.peer.requests[:-1] if redirect_on_post else case.peer.requests)
    )
    assert case.peer.opened <= 4
    assert not case.held
    assert case.exit_dispositions == [(False, redirect_on_post)]


@pytest.mark.usefixtures("simulated_read_only")
@pytest.mark.parametrize(
    "answer",
    [
        b'{"model":"fixture:1b","done":true,"done_reason":"stop"}',
        b'{"model":"fixture:1b:local","done":true,"done_reason":"length"}',
        b'{"model":"fixture:1b:local","done":true,"done":false}',
        b'{"model":"fixture:1b:local","metric":1e9999}',
        _wire({**_chat_answer(), "message": {"role": "assistant", "tool_calls": [{}]}}),
    ],
)
def test_terminal_response_rejects_wrong_alias_incomplete_tools_and_ambiguous_json(
    monkeypatch: pytest.MonkeyPatch,
    fixture_store: _Fixture,
    answer: bytes,
) -> None:
    case = _Case(monkeypatch, fixture_store)
    case.peer.replies = [*_inventories(fixture_store.lease.model_digest), _Reply(answer)]
    with pytest.raises(OllamaControlError):
        case.run()
    assert case.released == 1 and not case.held


@pytest.mark.usefixtures("simulated_read_only")
def test_framing_enforces_absolute_deadline_on_stalled_response(
    monkeypatch: pytest.MonkeyPatch,
    fixture_store: _Fixture,
) -> None:
    case = _Case(monkeypatch, fixture_store)
    case.peer.replies = [
        *_inventories(fixture_store.lease.model_digest),
        _Reply(
            b"{",
            stall=True,
            headers=(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 10\r\n\r\n"
            ),
        ),
    ]
    started = time.monotonic()
    with pytest.raises(OllamaControlError, match="transport"):
        case.run(duration=0.15)
    assert case.released == 1 and not case.held
    assert time.monotonic() - started < 2


@pytest.mark.usefixtures("simulated_read_only")
def test_stock_chunk_framing_and_size_cap(
    monkeypatch: pytest.MonkeyPatch,
    fixture_store: _Fixture,
) -> None:
    case = _Case(monkeypatch, fixture_store)
    answer = _wire(_chat_answer())
    case.peer.replies = [
        *_inventories(fixture_store.lease.model_digest),
        _Reply(
            f"{len(answer):x}\r\n".encode() + answer + b"\r\n0\r\n\r\n",
            headers=(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                b"Transfer-Encoding: chunked\r\n\r\n"
            ),
        ),
    ]
    assert json.loads(case.run())["model"] == _TAG
    case.confirm_synthetic_drain()
    case.peer.opened = 0
    with pytest.raises(OllamaControlError, match="limit"):
        case.run(limit=20)


@pytest.mark.parametrize(
    ("origin", "address"),
    [
        ("http://synthetic.invalid:8443", _ADDRESS),
        ("https://user@synthetic.invalid:8443", _ADDRESS),
        (_ORIGIN + "/somewhere", _ADDRESS),
        (_ORIGIN, "public.invalid"),
        (_ORIGIN, "8.8.8.8"),
    ],
)
def test_transport_requires_exact_private_https_configuration(
    monkeypatch: pytest.MonkeyPatch,
    fixture_store: _Fixture,
    origin: str,
    address: str,
) -> None:
    case = _Case(monkeypatch, fixture_store)
    with pytest.raises(ValueError, match="endpoint_invalid"):
        ControlledOllama(
            origin=origin,
            address=address,
            certificate_sha256=_FINGERPRINT,
            model_root=fixture_store.root,
            acquire_host_control=case._acquire,
        )
    assert case.peer.opened == 0


@pytest.mark.usefixtures("simulated_read_only")
@pytest.mark.parametrize(
    "change",
    [
        {"model": "different:tag"},
        {"tools": []},
        {"_debug_render_only": True},
        {"stream": True},
        {"options": {"num_ctx": 128, "num_predict": 32, "temperature": 0, "num_thread": 16}},
    ],
)
def test_unapproved_prepared_request_never_writes_inference(
    monkeypatch: pytest.MonkeyPatch,
    fixture_store: _Fixture,
    change: dict[str, object],
) -> None:
    case = _Case(monkeypatch, fixture_store)
    case.prepared = {**_prepared("/api/chat"), **change}
    case.peer.replies = [*_inventories(fixture_store.lease.model_digest), _Reply(b"{}")]
    with pytest.raises(OllamaControlError, match="payload"):
        case.run()
    assert len(case.peer.requests) == 3
    assert all(request.startswith(b"GET ") for request in case.peer.requests)


@pytest.mark.usefixtures("simulated_read_only")
def test_catalog_digest_mismatch_prevents_inference(
    monkeypatch: pytest.MonkeyPatch,
    fixture_store: _Fixture,
) -> None:
    case = _Case(monkeypatch, fixture_store)
    case.peer.replies = _inventories("2" * 64)
    with pytest.raises(OllamaControlError, match="catalog"):
        case.run()
    assert case.released == 0 and len(case.peer.requests) == 3


@pytest.mark.usefixtures("simulated_read_only")
def test_lease_artifact_and_tls_preparation_and_cleanup_stay_outside_serving(
    monkeypatch: pytest.MonkeyPatch,
    fixture_store: _Fixture,
) -> None:
    case = _Case(monkeypatch, fixture_store)
    case.chat_ready()
    phases: list[str] = []

    def stall(phase: str) -> None:
        phases.append(phase)
        time.sleep(0.15)

    verify = ollama_artifacts.verify_model_artifact
    load = ssl.SSLContext.load_default_certs

    def slow_verify(root: Path, tag: str, digest: str, deadline: float) -> None:
        stall("filesystem")
        verify(root, tag, digest, deadline)

    def slow_tls(context: ssl.SSLContext, purpose: ssl.Purpose) -> None:
        stall("tls")
        load(context, purpose)

    case.enter_control = lambda: stall("entry")
    case.exit_control = lambda: stall("exit")
    monkeypatch.setattr(ollama_controlled, "verify_model_artifact", slow_verify)
    monkeypatch.setattr(ssl.SSLContext, "load_default_certs", slow_tls)
    with case.provider.prepare(
        tag=_TAG, expected=case.model, valid_until=time.monotonic() + 5
    ) as pin:
        assert phases == ["entry", "filesystem", "tls"]
        assert json.loads(case.serve(pin, duration=0.1))["model"] == _TAG
        assert "exit" not in phases and case.held
    assert phases == ["entry", "filesystem", "tls", "exit"] and not case.held


@pytest.mark.usefixtures("simulated_read_only")
def test_prepared_provider_is_one_shot_and_an_unused_scope_expires_on_exit(
    monkeypatch: pytest.MonkeyPatch,
    fixture_store: _Fixture,
) -> None:
    case = _Case(monkeypatch, fixture_store)
    case.chat_ready()
    expires = time.monotonic() + 10
    with case.provider.prepare(tag=_TAG, expected=case.model, valid_until=expires) as pin:
        case.serve(pin)
        with pytest.raises(OllamaControlError, match="prepared_scope"):
            case.serve(pin)
    case.confirm_synthetic_drain()
    with case.provider.prepare(tag=_TAG, expected=case.model, valid_until=expires) as unused:
        assert case.held
    with pytest.raises(OllamaControlError, match="prepared_scope"):
        case.serve(unused)
    assert case.released == 1 and case.peer.opened == 4


@pytest.mark.usefixtures("simulated_read_only")
@pytest.mark.parametrize("mismatch", ["origin", "tag", "digest", "runtime", "deadline"])
def test_prepared_provider_checks_exact_scope_before_transport(
    monkeypatch: pytest.MonkeyPatch,
    fixture_store: _Fixture,
    mismatch: str,
) -> None:
    case = _Case(monkeypatch, fixture_store)
    expires = time.monotonic() + 10

    def blocked(_: OllamaServingIdentity) -> bytes:
        pytest.fail("payload must remain withheld")

    with (
        case.provider.prepare(tag=_TAG, expected=case.model, valid_until=expires) as pin,
        pytest.raises(OllamaControlError, match="request_scope"),
    ):
        expected = case.model
        if mismatch == "digest":
            expected = replace(expected, digest="0" * 64)
        elif mismatch == "runtime":
            expected = replace(expected, runtime="0.25.0")
        pin(
            origin="https://else.invalid" if mismatch == "origin" else _ORIGIN,
            endpoint="/api/chat",
            tag="other:1b" if mismatch == "tag" else _TAG,
            expected=expected,
            deadline=expires + 1 if mismatch == "deadline" else expires,
            response_limit=2048,
            request_bytes=blocked,
        )
    assert case.peer.opened == 0


@pytest.mark.usefixtures("simulated_read_only")
def test_prepared_provider_keeps_thread_ownership_and_refuses_expired_call(
    monkeypatch: pytest.MonkeyPatch,
    fixture_store: _Fixture,
) -> None:
    case = _Case(monkeypatch, fixture_store)
    with (
        ThreadPoolExecutor(max_workers=1) as test_thread,
        case.provider.prepare(
            tag=_TAG, expected=case.model, valid_until=time.monotonic() + 10
        ) as pin,
    ):
        attempted = test_thread.submit(case.serve, pin)
        with pytest.raises(OllamaControlError, match="prepared_scope"):
            attempted.result(timeout=3)
        with pytest.raises(OllamaControlError, match="deadline"):
            case.serve(pin, duration=-1)
    assert case.released == case.peer.opened == 0
    assert not case.protection_active and case.exit_dispositions == [(True, False)]


@pytest.mark.usefixtures("simulated_read_only")
def test_scope_closed_during_release_withholds_inference_write(
    monkeypatch: pytest.MonkeyPatch,
    fixture_store: _Fixture,
) -> None:
    case = _Case(monkeypatch, fixture_store)
    case.chat_ready()
    context = case.provider.prepare(
        tag=_TAG, expected=case.model, valid_until=time.monotonic() + 10
    )
    pin = context.__enter__()
    with ThreadPoolExecutor(max_workers=1) as test_thread:

        def abandon() -> None:
            test_thread.submit(context.__exit__, None, None, None).result(timeout=3)

        with pytest.raises(OllamaControlError, match="prepared_scope"):
            case.serve(pin, before_release=abandon)
    assert not case.protection_active and case.exit_dispositions == [(True, False)]
    assert len(case.peer.requests) == 3
    assert all(request.startswith(b"GET ") for request in case.peer.requests)


@pytest.mark.usefixtures("simulated_read_only")
def test_scope_closed_after_post_discards_response_and_leaves_drain_to_owner(
    monkeypatch: pytest.MonkeyPatch,
    fixture_store: _Fixture,
) -> None:
    case = _Case(monkeypatch, fixture_store)
    case.chat_ready()
    context = case.provider.prepare(
        tag=_TAG, expected=case.model, valid_until=time.monotonic() + 10
    )
    pin = context.__enter__()
    exited_after_post: list[bool] = []
    case.exit_control = lambda: exited_after_post.append(
        case.peer.requests[-1].startswith(b"POST ")
    )
    old_drain = _Writer.drain

    with ThreadPoolExecutor(max_workers=1) as test_thread:

        async def drain_and_abandon(writer: _Writer) -> None:
            await old_drain(writer)
            if writer.contents.startswith(b"POST "):
                closing = test_thread.submit(context.__exit__, None, None, None)
                await asyncio.wait_for(asyncio.wrap_future(closing), timeout=3)

        monkeypatch.setattr(_Writer, "drain", drain_and_abandon)
        with pytest.raises(OllamaControlError, match="prepared_scope"):
            case.serve(pin)
    assert case.released == 1 and exited_after_post == [True]
    assert case.protection_active and case.exit_dispositions == [(True, True)]
    case.confirm_synthetic_drain()
    assert not case.drain_pending


@pytest.mark.usefixtures("simulated_read_only")
def test_elapsed_deadline_after_sync_validation_rejects_terminal_response(
    monkeypatch: pytest.MonkeyPatch,
    fixture_store: _Fixture,
) -> None:
    case = _Case(monkeypatch, fixture_store)
    case.chat_ready()
    terminal = ollama_controlled._terminal_response

    def delayed_terminal(
        answer: dict[str, object],
        endpoint: Literal["/api/chat", "/api/embed"],
        alias: str,
        tag: str,
    ) -> bytes:
        time.sleep(0.15)
        return terminal(answer, endpoint, alias, tag)

    monkeypatch.setattr(ollama_controlled, "_terminal_response", delayed_terminal)
    with pytest.raises(OllamaControlError, match="deadline"):
        case.run(duration=0.1)
    assert case.released == 1 and not case.held


@pytest.mark.usefixtures("simulated_read_only")
def test_real_typed_judge_uses_prepared_provider_and_reports_exact_provenance(
    monkeypatch: pytest.MonkeyPatch,
    fixture_store: _Fixture,
) -> None:
    case = _Case(monkeypatch, fixture_store)
    judgment = {"status": "observed", "ref": "ref:bound"}
    raw = {**_chat_answer(), "message": {"role": "assistant", "content": _wire(judgment).decode()}}
    case.peer.replies = [*_inventories(case.model.digest), _Reply(_wire(raw))]
    model = Model(
        _TAG,
        case.model.digest,
        "fixture",
        "q4",
        1_000,
        frozenset({Modality.TEXT}),
        True,
        frozenset({Think.OFF}),
        512,
        64,
        frozenset({case.model.runtime}),
        2_000,
        40,
        ModelState.ENABLED,
    )
    task = Task.ROUTINE_EXTRACTION
    key = ProfileKey(task, "profile-v1", "policy-v1")
    scope = SourceScope(SourceKind.MEETING, Classification.SYNTHETIC_TEST)
    profile = TaskProfile(
        key,
        frozenset({scope}),
        "wire-v1",
        "validator-v1",
        256,
        32,
        1,
        1_000,
        2_000,
        1,
        mode=Mode.ACTIVE,
        primary=_TAG,
    )
    qualification = Qualification(
        key, scope, Role.PRIMARY, case.model.digest, case.model.runtime, "a" * 64
    )
    policy = RoutePolicy(
        {task: profile},
        {_TAG: model},
        {_TAG: case.model},
        (qualification,),
        "embed:1",
        "d" * 64,
        _TAG,
        case.model.digest,
    )
    binding = "1" * 64
    route = RouteRequest(key, scope, Authority.PERMITTED, binding, 1, 800)
    authorization = "e" * 64
    output = RoutedOutputContract(
        "wire-v1",
        "validator-v1",
        {
            "type": "object",
            "required": ["status", "ref"],
            "properties": {"status": {"const": "observed"}, "ref": {"const": "ref:bound"}},
            "additionalProperties": False,
        },
        lambda request, answer: request.route.evidence_digest == binding and answer == judgment,
    )
    with case.provider.prepare(
        tag=_TAG, expected=case.model, valid_until=time.monotonic() + 5
    ) as pin:
        adapter = OllamaLocalModel(
            base_url=_ORIGIN,
            embed_model="embed:1",
            judge_model=_TAG,
            timeout_s=2,
            routed_policy=policy,
            routed_outputs={key: output},
            pin_model=pin,
        )
        request = RoutedJudgeRequest(
            route,
            authorization,
            time.monotonic() + 1,
            Role.PRIMARY,
            "prompt-v1",
            "synthetic fixture",
            "bound synthetic input",
        )
        result = adapter.judge_routed(request, current_authorization_sha256=authorization)
    assert result.result.output == judgment
    assert result.result.model == _TAG
    assert result.result.runtime_version == case.model.runtime
    assert result.result.prompt_version == "prompt-v1"
    assert result.result.input_truncated is False
    assert result.qualification == qualification
    post = [request for request in case.peer.requests if request.startswith(b"POST ")]
    assert len(post) == 1
    assert json.loads(post[0].split(b"\r\n\r\n", 1)[1])["model"] == _ALIAS


@pytest.mark.usefixtures("simulated_read_only")
@pytest.mark.parametrize("caught", [False, True])
def test_possible_post_holds_protections_across_dirty_and_clean_exit(
    monkeypatch: pytest.MonkeyPatch,
    fixture_store: _Fixture,
    caught: bool,
) -> None:
    case = _Case(monkeypatch, fixture_store)
    case.chat_ready()
    old_drain = _Writer.drain

    async def fail_after_enqueue(writer: _Writer) -> None:
        await old_drain(writer)
        if writer.contents.startswith(b"POST "):
            raise OSError("synthetic transport interruption")

    monkeypatch.setattr(_Writer, "drain", fail_after_enqueue)
    expires = time.monotonic() + 10
    prepared = case.provider.prepare(tag=_TAG, expected=case.model, valid_until=expires)
    if caught:
        with prepared as pin:
            with pytest.raises(OllamaControlError, match="transport_unavailable"):
                case.serve(pin)
            with pytest.raises(OllamaControlError, match="prepared_scope"):
                case.serve(pin)
    else:
        with pytest.raises(OllamaControlError, match="transport_unavailable"), prepared as pin:
            case.serve(pin)

    assert case.exit_dispositions == [(caught, True)]
    assert not case.held and case.protection_active
    with pytest.raises(OllamaControlError, match="fixture_independent_drain_pending"):
        case.run()
    assert case.released == 1 and len(case.peer.requests) == 4
    case.confirm_synthetic_drain()
    assert not case.drain_pending


@pytest.mark.usefixtures("simulated_read_only")
def test_first_post_write_failure_arms_before_transport_can_confirm_any_bytes(
    monkeypatch: pytest.MonkeyPatch,
    fixture_store: _Fixture,
) -> None:
    case = _Case(monkeypatch, fixture_store)
    case.chat_ready()
    previous_write = _Writer.write

    def fail_first_post_write(writer: _Writer, value: bytes) -> None:
        previous_write(writer, value)
        if value.startswith(b"POST "):
            raise OSError("synthetic partial write")

    monkeypatch.setattr(_Writer, "write", fail_first_post_write)
    with pytest.raises(OllamaControlError, match="transport_unavailable"):
        case.run()
    assert len(case.peer.requests) == 3 and case.released == 1
    assert case.protection_active and case.exit_dispositions == [(False, True)]
    case.confirm_synthetic_drain()
    assert not case.drain_pending


def _prepare_without_serving(case: _Case) -> None:
    with case.provider.prepare(tag=_TAG, expected=case.model, valid_until=time.monotonic() + 10):
        pass


@pytest.fixture
def artifact_hashes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def record(root: Path, tag: str, digest: str, deadline: float) -> None:
        calls.append(digest)
        ollama_artifacts.verify_model_artifact(root, tag, digest, deadline)

    monkeypatch.setattr(ollama_controlled, "verify_model_artifact", record)
    return calls


@pytest.mark.usefixtures("simulated_read_only")
@pytest.mark.parametrize("generation", [None, "3" * 64])
def test_full_hash_reused_only_with_fresh_lease_for_same_generation(
    monkeypatch: pytest.MonkeyPatch,
    fixture_store: _Fixture,
    artifact_hashes: list[str],
    generation: str | None,
) -> None:
    case = _Case(monkeypatch, fixture_store)
    fixture_store.lease = replace(fixture_store.lease, artifact_generation_sha256=generation)
    entered: list[bool] = []
    case.enter_control = lambda: entered.append(True)

    _prepare_without_serving(case)
    _prepare_without_serving(case)

    assert len(artifact_hashes) == (1 if generation else 2)
    assert entered == [True, True] and case.exit_dispositions == [(True, False)] * 2
    assert case.peer.opened == 0


@pytest.mark.usefixtures("simulated_read_only")
@pytest.mark.parametrize("drift", ["generation", "incarnation", "physical_root", "manifest"])
def test_binding_drift_forces_a_new_full_hash(
    monkeypatch: pytest.MonkeyPatch,
    fixture_store: _Fixture,
    artifact_hashes: list[str],
    drift: str,
) -> None:
    case = _Case(monkeypatch, fixture_store)
    fixture_store.lease = replace(fixture_store.lease, artifact_generation_sha256="3" * 64)
    _prepare_without_serving(case)

    if drift == "generation":
        fixture_store.lease = replace(fixture_store.lease, artifact_generation_sha256="4" * 64)
    elif drift == "incarnation":
        fixture_store.lease = replace(fixture_store.lease, incarnation_sha256="4" * 64)
    elif drift == "physical_root":
        old_root = fixture_store.root.with_name("old-root")
        fixture_store.root.rename(old_root)
        shutil.copytree(old_root, fixture_store.root)
    else:
        layers = cast("list[dict[str, object]]", fixture_store.content["layers"])
        layers.append(
            _descriptor(
                fixture_store.root,
                b"second fixture license",
                "application/vnd.ollama.image.license",
            )
        )
        fixture_store.store_manifest()
    _prepare_without_serving(case)
    _prepare_without_serving(case)

    assert len(artifact_hashes) == 2 and case.peer.opened == 0


@pytest.mark.usefixtures("simulated_read_only")
@pytest.mark.parametrize(
    "failure",
    [
        "egress",
        "listener",
        "generation",
        "origin",
        "address",
        "certificate",
        "owner",
        "missing_weight",
        "corrupt_weight",
        "linked_weight",
    ],
)
def test_failed_refresh_invalidates_existing_verification_and_withholds_payload(
    monkeypatch: pytest.MonkeyPatch,
    fixture_store: _Fixture,
    artifact_hashes: list[str],
    failure: str,
) -> None:
    case = _Case(monkeypatch, fixture_store)
    valid_lease = replace(fixture_store.lease, artifact_generation_sha256="3" * 64)
    fixture_store.lease = valid_lease
    original_weight = fixture_store.weight.read_bytes()
    _prepare_without_serving(case)

    if failure == "egress":
        fixture_store.lease = replace(valid_lease, local_egress_enforced=False)
    elif failure == "listener":
        fixture_store.lease = replace(valid_lease, listener_and_runners_bound=False)
    elif failure == "generation":
        fixture_store.lease = replace(valid_lease, artifact_generation_sha256="invalid")
    elif failure == "origin":
        fixture_store.lease = replace(valid_lease, origin="https://wrong.invalid")
    elif failure == "address":
        fixture_store.lease = replace(valid_lease, address="192.168.42.19")
    elif failure == "certificate":
        fixture_store.lease = replace(valid_lease, certificate_sha256="0" * 64)
    elif failure == "owner":

        def refuse() -> None:
            raise OllamaControlError("synthetic_owner_unavailable")

        case.enter_control = refuse
    elif failure == "missing_weight":
        fixture_store.weight.unlink()
    elif failure == "linked_weight":
        target = fixture_store.weight.with_suffix(".source")
        fixture_store.weight.rename(target)
        fixture_store.weight.symlink_to(target)
    else:
        fixture_store.weight.write_bytes(b"x" * len(original_weight))
    with pytest.raises(OllamaControlError):
        case.run()
    assert case.released == case.peer.opened == 0
    assert len(artifact_hashes) == (2 if failure == "corrupt_weight" else 1)

    fixture_store.lease = valid_lease
    case.enter_control = None
    if failure == "linked_weight":
        fixture_store.weight.unlink()
    if failure.endswith("_weight"):
        fixture_store.weight.write_bytes(original_weight)
    before_recovery = len(artifact_hashes)
    _prepare_without_serving(case)
    _prepare_without_serving(case)
    assert len(artifact_hashes) == before_recovery + 1


def test_read_only_mount_is_rechecked_even_after_a_successful_full_hash(
    monkeypatch: pytest.MonkeyPatch,
    fixture_store: _Fixture,
    artifact_hashes: list[str],
) -> None:
    case = _Case(monkeypatch, fixture_store)
    fixture_store.lease = replace(fixture_store.lease, artifact_generation_sha256="3" * 64)

    with monkeypatch.context() as simulated:
        simulated.setattr(ollama_artifacts, "_read_only", lambda _: None)
        _prepare_without_serving(case)
    with pytest.raises(OllamaControlError, match="artifact_writable"):
        case.run()
    assert case.released == case.peer.opened == 0 and len(artifact_hashes) == 1
    with monkeypatch.context() as simulated:
        simulated.setattr(ollama_artifacts, "_read_only", lambda _: None)
        _prepare_without_serving(case)
    assert len(artifact_hashes) == 2


@pytest.mark.usefixtures("simulated_read_only")
def test_concurrent_fresh_leases_publish_one_verified_entry(
    monkeypatch: pytest.MonkeyPatch,
    fixture_store: _Fixture,
    artifact_hashes: list[str],
) -> None:
    case = _Case(monkeypatch, fixture_store)
    fixture_store.lease = replace(fixture_store.lease, artifact_generation_sha256="3" * 64)
    both_leases = Barrier(2, timeout=3)
    calls: list[int] = []

    def simultaneous_control() -> None:
        calls.append(both_leases.wait())

    case.enter_control = simultaneous_control
    with ThreadPoolExecutor(max_workers=2) as test_threads:
        first = test_threads.submit(_prepare_without_serving, case)
        second = test_threads.submit(_prepare_without_serving, case)
        first.result(timeout=5)
        second.result(timeout=5)

    assert sorted(calls) == [0, 1] and len(artifact_hashes) == 1
    assert case.exit_dispositions == [(True, False)] * 2 and case.peer.opened == 0


@pytest.mark.usefixtures("simulated_read_only")
def test_missing_generation_evicts_preexisting_verification(
    monkeypatch: pytest.MonkeyPatch,
    fixture_store: _Fixture,
    artifact_hashes: list[str],
) -> None:
    case = _Case(monkeypatch, fixture_store)
    verified = replace(fixture_store.lease, artifact_generation_sha256="3" * 64)
    fixture_store.lease = verified
    _prepare_without_serving(case)
    fixture_store.lease = replace(verified, artifact_generation_sha256=None)
    _prepare_without_serving(case)
    fixture_store.lease = verified
    _prepare_without_serving(case)
    assert len(artifact_hashes) == 3 and case.peer.opened == 0


@pytest.mark.usefixtures("simulated_read_only")
def test_local_model_from_is_digest_bound_metadata_for_hash_and_cache(
    monkeypatch: pytest.MonkeyPatch,
    fixture_store: _Fixture,
    artifact_hashes: list[str],
    tmp_path: Path,
) -> None:
    layers = cast("list[dict[str, object]]", fixture_store.content["layers"])
    old_digest = fixture_store.lease.model_digest
    # The asserted source does not exist. The verified weight is the other
    # file, relative to the opened blobs directory and named by its digest.
    provenance = tmp_path.resolve() / ".vendor-parent" / "blobs" / fixture_store.weight.name
    layers[0]["from"] = str(provenance)
    fixture_store.store_manifest()
    assert fixture_store.lease.model_digest != old_digest
    with pytest.raises(OllamaControlError, match="artifact_hash_or_change"):
        ollama_artifacts.verify_model_artifact(
            fixture_store.root, _TAG, old_digest, time.monotonic() + 5
        )

    case = _Case(monkeypatch, fixture_store)
    fixture_store.lease = replace(fixture_store.lease, artifact_generation_sha256="3" * 64)
    _prepare_without_serving(case)
    _prepare_without_serving(case)
    assert artifact_hashes == [fixture_store.lease.model_digest]
    assert case.peer.opened == 0

    # Provenance cannot provide or substitute the actual descriptor blob.
    fixture_store.weight.write_bytes(b"x" * fixture_store.weight.stat().st_size)
    with pytest.raises(OllamaControlError, match="artifact_hash_or_change"):
        _prepare_without_serving(case)


@pytest.mark.usefixtures("simulated_read_only")
@pytest.mark.parametrize(
    "invalid",
    [
        "remote",
        "network",
        "relative",
        "userinfo",
        "repeated-slash",
        "dot",
        "dot-dot",
        "escaped",
        "control",
        "mismatch",
        "uppercase",
        "terminal-slash",
        "oversized-segment",
        "oversized-path",
        "non-string",
        "license",
        "config",
        "extra-key",
        "duplicate-model",
    ],
)
def test_invalid_model_from_is_rejected_by_hash_and_cache_plan(
    fixture_store: _Fixture, invalid: str
) -> None:
    layers = cast("list[dict[str, object]]", fixture_store.content["layers"])
    blob_name = fixture_store.weight.name
    accepted = f"/fixture/.ollama/blobs/{blob_name}"
    alternatives: dict[str, object] = {
        "remote": f"https://fixture.invalid/blob/{blob_name}",
        "network": f"//fixture.invalid/{blob_name}",
        "relative": f"fixture/{blob_name}",
        "userinfo": f"/fixture@domain.invalid/{blob_name}",
        "repeated-slash": f"/fixture//{blob_name}",
        "dot": f"/fixture/./{blob_name}",
        "dot-dot": f"/fixture/../{blob_name}",
        "escaped": f"/fixture/%2e%2e/{blob_name}",
        "control": f"/fixture/\n/{blob_name}",
        "mismatch": f"/fixture/sha256-{'0' * 64}",
        "uppercase": f"/fixture/sha256-{blob_name[7:].upper()}",
        "terminal-slash": f"{accepted}/",
        "oversized-segment": f"/{'a' * 256}/{blob_name}",
        "oversized-path": "/" + "a/" * 2048 + blob_name,
        "non-string": [accepted],
    }
    if invalid == "config":
        config = cast("dict[str, object]", fixture_store.content["config"])
        config["from"] = f"/fixture/{str(config['digest']).replace(':', '-')}"
    elif invalid == "license":
        layers[1]["from"] = f"/fixture/{str(layers[1]['digest']).replace(':', '-')}"
    else:
        layers[0]["from"] = alternatives.get(invalid, accepted)
        if invalid == "extra-key":
            layers[0]["url"] = "https://fixture.invalid"
        elif invalid == "duplicate-model":
            layers.append(layers[0].copy())
    fixture_store.store_manifest()

    for operation in (ollama_artifacts.verify_model_artifact, ollama_artifacts.artifact_root_stamp):
        with pytest.raises(OllamaControlError, match=r"descriptor_invalid|artifact_limit"):
            operation(
                fixture_store.root, _TAG, fixture_store.lease.model_digest, time.monotonic() + 5
            )

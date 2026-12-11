"""Controlled serving checks with only synthetic stores and in-memory TLS peers."""

from __future__ import annotations

import asyncio
import hashlib
import json
import ssl
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, cast

import pytest

from my_pa.domain.modeling.local_model_policy import ObservedModel
from my_pa.infrastructure.local_model import ollama_artifacts
from my_pa.infrastructure.local_model.ollama import OllamaServingIdentity, PinOllamaModel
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
        self.released = 0
        self.prepared: dict[str, object] | None = None
        self.provider: PinOllamaModel = ControlledOllama(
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
    ) -> Iterator[OllamaHostLease]:
        assert (origin, tag, model.digest) == (_ORIGIN, _TAG, self.fixture.lease.model_digest)
        assert deadline > time.monotonic()
        self.held = True
        try:
            yield self.fixture.lease
        finally:
            self.held = False

    def run(
        self,
        endpoint: Literal["/api/chat", "/api/embed"] = "/api/chat",
        *,
        limit: int = 2048,
        duration: float = 4,
    ) -> bytes:
        expected = ObservedModel(self.fixture.lease.model_digest, "0.24.0", True)

        def prepare(serving: OllamaServingIdentity) -> bytes:
            assert self.held
            assert serving == OllamaServingIdentity(_ORIGIN, expected, True)
            self.released += 1
            return _wire(self.prepared or _prepared(endpoint))

        reply = self.provider(
            origin=_ORIGIN,
            endpoint=endpoint,
            tag=_TAG,
            expected=expected,
            deadline=time.monotonic() + duration,
            response_limit=limit,
            request_bytes=prepare,
        )
        assert reply.serving.model == expected and reply.input_complete
        return reply.raw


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

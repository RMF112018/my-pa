"""WP-LMR-1: the local-model adapter against a fake runtime on a loopback socket.

A real `http.server` on 127.0.0.1 answers as the runtime would, from a script, so
the adapter's own `urllib` code runs end to end: batching and truncation, vector
validation and normalisation, the cached probe, JSON-constrained judgements with
one retry, and the mapping of every failure to the two errors a caller handles.
No model, no network beyond loopback. Every text is synthetic.
"""

from __future__ import annotations

import json
import math
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from my_pa.contracts.local_model import (
    EmbedRequest,
    JudgeRequest,
    LocalModelBadOutput,
    LocalModelUnavailable,
)
from my_pa.infrastructure.local_model.ollama import OllamaLocalModel

Reply = tuple[int, object]


@dataclass
class _Runtime:
    """The script the fake runtime answers from, and what it was asked."""

    routes: dict[str, Callable[[dict[str, Any]], Reply]] = field(default_factory=dict)
    requests: list[tuple[str, dict[str, Any]]] = field(default_factory=list)


@pytest.fixture
def runtime() -> Iterator[tuple[_Runtime, str]]:
    state = _Runtime()

    class Handler(BaseHTTPRequestHandler):
        def _answer(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length)) if length else {}
            state.requests.append((self.path, body))
            route = state.routes.get(self.path)
            status, payload = route(body) if route else (404, {"error": "not found"})
            raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_GET = _answer  # noqa: N815 - the stdlib's handler naming
        do_POST = _answer  # noqa: N815

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            del format, args

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield state, f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def _model(base: str, **overrides: Any) -> OllamaLocalModel:  # noqa: ANN401
    values: dict[str, Any] = {
        "base_url": base,
        "embed_model": "embedder:test",
        "judge_model": "judge:test",
        "timeout_s": 2.0,
    }
    values.update(overrides)
    return OllamaLocalModel(**values)


def _version(body: dict[str, Any]) -> Reply:
    del body
    return 200, {"version": "0.24.0"}


def _embeddings(body: dict[str, Any]) -> Reply:
    return 200, {"embeddings": [[3.0, 4.0] for _ in body["input"]]}


def test_embed_batches_normalises_and_reports_truncation(runtime: tuple[_Runtime, str]) -> None:
    state, base = runtime
    state.routes["/api/embed"] = _embeddings
    result = _model(base, max_embed_chars=5).embed(
        EmbedRequest(texts=("short", "much longer text"), purpose="index")
    )
    assert result.model == "embedder:test"
    assert result.dims == 2
    assert result.truncated == (False, True)
    assert result.vectors == ((0.6, 0.8), (0.6, 0.8))
    [(path, body)] = state.requests
    assert path == "/api/embed"
    # WP-PDI-20e corrective 2: the token context is asked for explicitly.
    assert body == {
        "model": "embedder:test",
        "input": ["short", "much "],
        "truncate": True,
        "options": {"num_ctx": 8192},
    }


@pytest.mark.parametrize(
    "payload",
    [
        {"embeddings": [[1.0, 0.0]]},  # one vector for two texts
        {"embeddings": [[1.0, 0.0], [1.0]]},  # dimensions differ
        {"embeddings": [[0.0, 0.0], [1.0, 0.0]]},  # a zero vector cannot be normalised
        {"embeddings": [["a", 1.0], [1.0, 0.0]]},  # not numbers
        {"nothing": True},
    ],
)
def test_a_malformed_embed_answer_is_bad_output(
    runtime: tuple[_Runtime, str], payload: object
) -> None:
    state, base = runtime
    state.routes["/api/embed"] = lambda body: (200, payload)
    with pytest.raises(LocalModelBadOutput):
        _model(base).embed(EmbedRequest(texts=("a", "b"), purpose="index"))


def test_a_body_that_is_not_json_is_bad_output(runtime: tuple[_Runtime, str]) -> None:
    state, base = runtime
    state.routes["/api/embed"] = lambda body: (200, b"<html>")
    with pytest.raises(LocalModelBadOutput):
        _model(base).embed(EmbedRequest(texts=("a",), purpose="index"))


def test_an_http_error_is_unavailable_and_names_only_the_status(
    runtime: tuple[_Runtime, str],
) -> None:
    state, base = runtime
    state.routes["/api/embed"] = lambda body: (500, {"error": "secret runtime detail"})
    with pytest.raises(LocalModelUnavailable) as raised:
        _model(base).embed(EmbedRequest(texts=("private text",), purpose="index"))
    assert str(raised.value) == "http_status_500"


def test_an_unreachable_runtime_is_unavailable_and_probes_down() -> None:
    # Port 9 on loopback: nothing listens, the connection is refused at once.
    model = _model("http://127.0.0.1:9", timeout_s=1.0)
    with pytest.raises(LocalModelUnavailable) as raised:
        model.embed(EmbedRequest(texts=("a",), purpose="index"))
    assert str(raised.value) == "unreachable"
    assert model.available() is False


def test_the_probe_is_cached_up_and_down(runtime: tuple[_Runtime, str]) -> None:
    state, base = runtime
    state.routes["/api/version"] = _version
    now = [100.0]
    model = _model(base, clock=lambda: now[0])
    assert model.available() is True
    assert model.available() is True
    assert len(state.requests) == 1
    del state.routes["/api/version"]
    now[0] += 30
    assert model.available() is True  # still inside the cached minute
    now[0] += 31
    assert model.available() is False
    state.routes["/api/version"] = _version
    now[0] += 10
    assert model.available() is False  # a down answer is cached too
    now[0] += 60
    assert model.available() is True


def _judge_request(**overrides: Any) -> JudgeRequest:  # noqa: ANN401
    values: dict[str, Any] = {
        "task": "relevance",
        "prompt_version": "relevance_v1",
        "system": "Answer in JSON.",
        "user": "Is this about the crane?",
        "json_schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}},
        "max_input_chars": 1000,
    }
    values.update(overrides)
    return JudgeRequest(**values)


def test_judge_asks_for_json_at_the_low_think_level_and_records_provenance(
    runtime: tuple[_Runtime, str],
) -> None:
    state, base = runtime
    state.routes["/api/version"] = _version
    state.routes["/api/chat"] = lambda body: (
        200,
        {"message": {"thinking": "reasoning {not json}", "content": '{"ok": true}'}},
    )
    result = _model(base).judge(_judge_request(user="0123456789", max_input_chars=4))
    assert result.output == {"ok": True}
    assert result.model == "judge:test"
    assert result.prompt_version == "relevance_v1"
    assert result.runtime_version == "0.24.0"
    assert result.input_truncated is True
    assert result.latency_ms >= 0
    chat = next(body for path, body in state.requests if path == "/api/chat")
    assert chat["think"] == "low" and chat["stream"] is False
    assert chat["format"] == {"type": "object", "properties": {"ok": {"type": "boolean"}}}
    assert chat["messages"][1] == {"role": "user", "content": "0123"}
    assert chat["options"] == {"temperature": 0.0, "num_ctx": 8192}


def test_judge_without_a_schema_asks_for_plain_json(runtime: tuple[_Runtime, str]) -> None:
    state, base = runtime
    state.routes["/api/chat"] = lambda body: (200, {"message": {"content": '{"a": 1}'}})
    _model(base).judge(_judge_request(json_schema=None))
    chat = next(body for path, body in state.requests if path == "/api/chat")
    assert chat["format"] == "json"


def test_judge_retries_once_then_answers(runtime: tuple[_Runtime, str]) -> None:
    state, base = runtime
    answers = iter(["not json", '{"ok": false}'])
    state.routes["/api/chat"] = lambda body: (200, {"message": {"content": next(answers)}})
    assert _model(base).judge(_judge_request()).output == {"ok": False}
    assert [path for path, _ in state.requests].count("/api/chat") == 2


def test_judge_gives_up_after_one_retry(runtime: tuple[_Runtime, str]) -> None:
    state, base = runtime
    state.routes["/api/chat"] = lambda body: (200, {"message": {"content": "[1, 2]"}})
    with pytest.raises(LocalModelBadOutput, match="judge_output_not_a_json_object"):
        _model(base).judge(_judge_request())
    assert [path for path, _ in state.requests].count("/api/chat") == 2


def test_a_redirect_is_refused_not_followed(runtime: tuple[_Runtime, str]) -> None:
    state, base = runtime
    state.routes["/api/embed"] = lambda body: (302, {"location": "elsewhere"})
    with pytest.raises(LocalModelUnavailable):
        _model(base).embed(EmbedRequest(texts=("a",), purpose="index"))


def test_only_an_http_base_url_is_accepted() -> None:
    with pytest.raises(ValueError, match="http or https"):
        _model("file:///etc/passwd")


def test_normalised_vectors_have_unit_length(runtime: tuple[_Runtime, str]) -> None:
    state, base = runtime
    state.routes["/api/embed"] = lambda body: (200, {"embeddings": [[0.3, -2.0, 7.5]]})
    [vector] = _model(base).embed(EmbedRequest(texts=("a",), purpose="index")).vectors
    assert math.isclose(math.fsum(value * value for value in vector), 1.0)


@pytest.mark.parametrize(("level", "sent"), [("off", False), ("low", "low"), ("high", "high")])
def test_the_think_setting_is_sent_as_a_level_or_false(
    runtime: tuple[_Runtime, str], level: str, sent: object
) -> None:
    state, base = runtime
    state.routes["/api/chat"] = lambda body: (200, {"message": {"content": "{}"}})
    _model(base, judge_think=level).judge(_judge_request())
    chat = next(body for path, body in state.requests if path == "/api/chat")
    assert chat["think"] == sent and type(chat["think"]) is type(sent)


def test_an_unknown_think_level_is_refused() -> None:
    with pytest.raises(ValueError, match="judge_think"):
        _model("http://127.0.0.1:9", judge_think="maximum")


def test_a_fresh_probe_bypasses_the_cached_answer(runtime: tuple[_Runtime, str]) -> None:
    state, base = runtime
    now = [100.0]
    model = _model(base, clock=lambda: now[0])
    assert model.available() is False  # nothing answers /api/version yet; cached down
    state.routes["/api/version"] = _version
    assert model.available() is False  # still the cached answer
    assert model.available(fresh=True) is True
    assert model.available() is True  # and the fresh answer is what is cached now


# --- owner 2026-12-21: short residency and the Mac capacity gate ---------------------


def test_keep_alive_is_sent_on_judge_and_embed_only_when_set(
    runtime: tuple[_Runtime, str],
) -> None:
    state, base = runtime
    state.routes["/api/version"] = _version
    state.routes["/api/embed"] = _embeddings
    state.routes["/api/chat"] = lambda body: (200, {"message": {"content": '{"ok": true}'}})
    short = _model(base, keep_alive_s=60)
    short.embed(EmbedRequest(texts=("alpha",), purpose="index"))
    short.judge(_judge_request())
    _model(base).judge(_judge_request())
    bodies = [body for path, body in state.requests if path in ("/api/embed", "/api/chat")]
    assert [body.get("keep_alive") for body in bodies] == [60, 60, None]
    assert "keep_alive" not in bodies[2]


def test_a_non_positive_keep_alive_is_refused() -> None:
    with pytest.raises(ValueError, match="positive"):
        _model("http://127.0.0.1:9", keep_alive_s=0)


@pytest.mark.parametrize(
    ("reply", "up"),
    [
        ((200, {"ok": True, "reasons": []}), True),
        ((200, {"ok": False, "reasons": ["memory_pressure"]}), False),
        ((200, {"ok": "yes"}), False),  # only a literal true lets the model run
        ((200, b"not json"), False),
        ((503, {"ok": True}), False),
    ],
)
def test_the_capacity_answer_gates_the_probe(
    runtime: tuple[_Runtime, str], reply: Reply, up: bool
) -> None:
    state, base = runtime
    state.routes["/api/version"] = _version
    state.routes["/capacity"] = lambda body: reply
    model = _model(base, capacity_url=f"{base}/capacity")
    assert model.available(fresh=True) is up
    paths = [path for path, _ in state.requests]
    # Busy: the runtime itself is never touched, not even its version probe.
    assert paths == (["/capacity", "/api/version"] if up else ["/capacity"])


def test_an_unreachable_capacity_endpoint_fails_closed(runtime: tuple[_Runtime, str]) -> None:
    state, base = runtime
    state.routes["/api/version"] = _version
    model = _model(base, capacity_url="http://127.0.0.1:9/capacity")
    assert model.available(fresh=True) is False
    assert state.requests == []


def test_without_a_capacity_url_the_probe_is_as_before(runtime: tuple[_Runtime, str]) -> None:
    state, base = runtime
    state.routes["/api/version"] = _version
    assert _model(base).available(fresh=True) is True
    assert [path for path, _ in state.requests] == ["/api/version"]


def test_a_non_http_capacity_url_is_refused() -> None:
    with pytest.raises(ValueError, match="capacity URL"):
        _model("http://127.0.0.1:9", capacity_url="file:///etc/passwd")

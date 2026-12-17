"""Synthetic routed wire checks. The trusted exchange and clock are in-process fakes."""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from io import BytesIO
from typing import Literal, cast
from urllib.request import OpenerDirector, Request

import pytest

from my_pa.contracts.local_model import (
    EmbedRequest,
    JudgeRequest,
    LocalModelBadOutput,
    LocalModelUnavailable,
    RoutedEmbedRequest,
    RoutedJudgeRequest,
    RoutedLocalModelPort,
    RoutedOutputContract,
)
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
    Trigger,
)
from my_pa.domain.modeling.local_model_visual import (
    VisualBinding,
    VisualLocator,
    VisualSource,
    validate_local_model_visual,
)
from my_pa.infrastructure.local_model.ollama import (
    OllamaLocalModel,
    OllamaServingIdentity,
    PinnedOllamaResponse,
)
from my_pa.infrastructure.meeting_notebooks.pages import grayscale_png

_ORIGIN = "http://owner-runtime.invalid:11434"
_RUNTIME = "0.24.0"
_AUTH = "e" * 64
_EVIDENCE = "d" * 64
_SCHEMA: dict[str, object] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "status": {"const": "observed"},
        "ref": {"const": "ref:bound"},
    },
    "required": ["status", "ref"],
}


def _accepts(request: RoutedJudgeRequest, answer: Mapping[str, object]) -> bool:
    return request.route.evidence_digest == _EVIDENCE and answer == {
        "status": "observed",
        "ref": "ref:bound",
    }


def _model(tag: str, digest: str, family: str, modality: Modality) -> Model:
    return Model(
        tag,
        digest,
        family,
        "q4",
        1_000,
        frozenset({modality}),
        True,
        frozenset({Think.OFF}),
        1_024,
        128,
        frozenset({_RUNTIME}),
        2_000,
        40,
        ModelState.ENABLED,
    )


_EMBEDDER = _model("embed:1", "a" * 64, "embed-family", Modality.EMBEDDING)
_JUDGE = _model("judge:1", "b" * 64, "judge-family", Modality.TEXT)
_REVIEWER = _model("review:1", "c" * 64, "review-family", Modality.TEXT)
_VISION = _model("vision:1", "f" * 64, "vision-family", Modality.IMAGE)


def _config(task: Task) -> tuple[RoutePolicy, RouteRequest]:
    key = ProfileKey(task, "profile-v1", "policy-v1")
    kind = SourceKind.NOTEBOOK if task is Task.VISUAL_OBSERVATION else SourceKind.MEETING
    scope = SourceScope(kind, Classification.SYNTHETIC_TEST)
    profile = TaskProfile(
        key,
        frozenset({scope}),
        "wire-v1",
        "validator-v1",
        512,
        0 if task is Task.EMBEDDING else 64,
        2,
        1_000,
        2_000,
        1,
        mode=Mode.ACTIVE,
        primary={
            Task.EMBEDDING: None,
            Task.VISUAL_OBSERVATION: _VISION.tag,
        }.get(task, _JUDGE.tag),
        independent=_REVIEWER.tag if task is Task.SUBSTANTIVE_JUDGMENT else None,
    )
    models = {
        Role.EMBEDDING: _EMBEDDER,
        Role.PRIMARY: _JUDGE,
        Role.INDEPENDENT: _REVIEWER,
        Role.VISION: _VISION,
    }
    policy = RoutePolicy(
        {task: profile},
        {model.tag: model for model in models.values()},
        {model.tag: ObservedModel(model.digest, _RUNTIME, True) for model in models.values()},
        tuple(
            Qualification(key, scope, role, model.digest, _RUNTIME, "1" * 64)
            for role, model in models.items()
        ),
        _EMBEDDER.tag,
        _EMBEDDER.digest,
        _JUDGE.tag,
        _JUDGE.digest,
    )
    triggers = frozenset({Trigger.MATERIAL}) if task is Task.SUBSTANTIVE_JUDGMENT else frozenset()
    return policy, RouteRequest(key, scope, Authority.PERMITTED, _EVIDENCE, 1, 800, triggers)


@dataclass
class _Clock:
    now: float = 10.0

    def __call__(self) -> float:
        return self.now


@dataclass
class _PinnedExchange:
    clock: _Clock = field(default_factory=_Clock)
    before: Callable[[OllamaServingIdentity], OllamaServingIdentity] = lambda identity: identity
    after: Callable[[OllamaServingIdentity], OllamaServingIdentity] = lambda identity: identity
    response: Callable[[str], bytes] | None = None
    skip_payload: bool = False
    repeat_payload: bool = False
    late_before: bool = False
    late_after: bool = False
    complete: bool = True
    refuse: bool = False
    sent: list[tuple[str, str, str, float, dict[str, object]]] = field(default_factory=list)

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
    ) -> PinnedOllamaResponse:
        assert response_limit > 0
        if self.refuse:
            raise LocalModelUnavailable("provider details are private")
        identity = OllamaServingIdentity(origin, expected, cloud_disabled=True)
        if self.late_before:
            self.clock.now = deadline
        if not self.skip_payload:
            self.sent.append(
                (origin, endpoint, tag, deadline, json.loads(request_bytes(self.before(identity))))
            )
        if self.repeat_payload:
            request_bytes(identity)
        if self.late_after:
            self.clock.now = deadline
        raw = self.response(tag) if self.response is not None else _response(tag)
        return PinnedOllamaResponse(self.after(identity), self.complete, raw)


def _response(tag: str, user_json: str = '{"status":"observed","ref":"ref:bound"}') -> bytes:
    return json.dumps(
        {
            "model": tag,
            "done": True,
            "done_reason": "stop",
            "message": {"role": "assistant", "content": user_json, "thinking": "hidden"},
        }
    ).encode()


def _routed(
    task: Task,
    exchange: _PinnedExchange | None,
    *,
    acceptance: Callable[[RoutedJudgeRequest, Mapping[str, object]], bool] = _accepts,
) -> tuple[RoutedLocalModelPort, RouteRequest]:
    policy, route = _config(task)
    result: RoutedLocalModelPort = OllamaLocalModel(
        base_url=_ORIGIN,
        embed_model=_EMBEDDER.tag,
        judge_model=_JUDGE.tag,
        timeout_s=3.0,
        routed_policy=policy,
        routed_outputs={
            route.profile: RoutedOutputContract("wire-v1", "validator-v1", _SCHEMA, acceptance)
        },
        pin_model=exchange,
        clock=exchange.clock if exchange is not None else _Clock(),
    )
    return result, route


def _judge(route: RouteRequest, role: Role = Role.PRIMARY) -> RoutedJudgeRequest:
    return RoutedJudgeRequest(route, _AUTH, 11.0, role, "prompt-v1", "fixture", "bound source")


def test_stock_route_has_no_installed_pin_and_sends_no_payload() -> None:
    adapter, route = _routed(Task.SUBSTANTIVE_JUDGMENT, None)
    with pytest.raises(LocalModelUnavailable, match="routed_serving_identity_unavailable"):
        adapter.judge_routed(_judge(route), current_authorization_sha256=_AUTH)


def test_primary_and_independent_use_their_pinned_roles_and_exact_bounds() -> None:
    exchange = _PinnedExchange()
    adapter, route = _routed(Task.SUBSTANTIVE_JUDGMENT, exchange)
    result = adapter.judge_routed(_judge(route), current_authorization_sha256=_AUTH)
    review = adapter.judge_routed(
        _judge(route, Role.INDEPENDENT), current_authorization_sha256=_AUTH
    )
    assert [row[:4] for row in exchange.sent] == [
        (_ORIGIN, "/api/chat", _JUDGE.tag, 10.8),
        (_ORIGIN, "/api/chat", _REVIEWER.tag, 10.8),
    ]
    assert exchange.sent[0][4] == {
        "model": _JUDGE.tag,
        "messages": [
            {"role": "system", "content": "fixture"},
            {"role": "user", "content": "bound source"},
        ],
        "format": _SCHEMA,
        "think": False,
        "stream": False,
        "options": {"temperature": 0, "num_ctx": 512, "num_predict": 64},
    }
    assert result.qualification.model_digest == _JUDGE.digest
    assert review.qualification.model_digest == _REVIEWER.digest
    assert review.qualification.role is Role.INDEPENDENT
    assert result.result.output == {"status": "observed", "ref": "ref:bound"}
    assert result.result.runtime_version == _RUNTIME
    assert "hidden" not in repr(result) and "bound source" not in repr(_judge(route))


@pytest.mark.parametrize(
    "tamper",
    [
        lambda proof: replace(proof, cloud_disabled=False),
        lambda proof: replace(proof, origin="https://different.invalid"),
        lambda proof: replace(proof, model=replace(proof.model, digest="0" * 64)),
        lambda proof: replace(proof, model=replace(proof.model, runtime="wrong")),
        lambda proof: replace(proof, model=replace(proof.model, local=False)),
    ],
)
def test_bad_pre_send_proof_never_releases_prompt(
    tamper: Callable[[OllamaServingIdentity], OllamaServingIdentity],
) -> None:
    exchange = _PinnedExchange(before=tamper)
    adapter, route = _routed(Task.SUBSTANTIVE_JUDGMENT, exchange)
    with pytest.raises(LocalModelUnavailable, match="routed_serving_identity_mismatch"):
        adapter.judge_routed(_judge(route), current_authorization_sha256=_AUTH)
    assert exchange.sent == []


def test_response_tags_are_not_attestation_and_incomplete_input_is_unavailable() -> None:
    exchange = _PinnedExchange(after=lambda proof: replace(proof, cloud_disabled=False))
    adapter, route = _routed(Task.SUBSTANTIVE_JUDGMENT, exchange)
    with pytest.raises(LocalModelUnavailable, match="routed_serving_identity_mismatch"):
        adapter.judge_routed(_judge(route), current_authorization_sha256=_AUTH)
    exchange.after = lambda proof: proof
    exchange.response = lambda tag: _response(tag + "other")
    with pytest.raises(LocalModelUnavailable, match="routed_serving_identity_mismatch"):
        adapter.judge_routed(_judge(route), current_authorization_sha256=_AUTH)
    exchange.response = None
    exchange.complete = False
    with pytest.raises(LocalModelUnavailable, match="routed_input_completeness_unverified"):
        adapter.judge_routed(_judge(route), current_authorization_sha256=_AUTH)
    assert len(exchange.sent) == 3


@pytest.mark.parametrize(
    "exchange", [_PinnedExchange(skip_payload=True), _PinnedExchange(repeat_payload=True)]
)
def test_provider_response_requires_one_authorized_body(exchange: _PinnedExchange) -> None:
    adapter, route = _routed(Task.SUBSTANTIVE_JUDGMENT, exchange)
    with pytest.raises(LocalModelUnavailable, match="routed_serving_identity_mismatch"):
        adapter.judge_routed(_judge(route), current_authorization_sha256=_AUTH)


@pytest.mark.parametrize(
    ("late_before", "late_after", "sends"),
    [(True, False, 0), (False, True, 1)],
)
def test_original_deadline_bounds_payload_and_success(
    late_before: bool, late_after: bool, sends: int
) -> None:
    exchange = _PinnedExchange(late_before=late_before, late_after=late_after)
    adapter, route = _routed(Task.SUBSTANTIVE_JUDGMENT, exchange)
    request = replace(_judge(route), deadline=10.05)
    with pytest.raises(LocalModelUnavailable, match="routed_deadline"):
        adapter.judge_routed(request, current_authorization_sha256=_AUTH)
    assert len(exchange.sent) == sends
    if sends:
        assert exchange.sent[0][3] == request.deadline


def test_expired_caller_and_revoked_scope_fail_before_model() -> None:
    exchange = _PinnedExchange()
    adapter, route = _routed(Task.SUBSTANTIVE_JUDGMENT, exchange)
    for caller_deadline in (10.0, float("inf")):
        with pytest.raises(LocalModelUnavailable, match="routed_deadline"):
            adapter.judge_routed(
                replace(_judge(route), deadline=caller_deadline), current_authorization_sha256=_AUTH
            )
    with pytest.raises(LocalModelUnavailable, match="routed_authority_unverified"):
        adapter.judge_routed(_judge(route), current_authorization_sha256=None)
    with pytest.raises(LocalModelUnavailable, match="routed_role_unavailable"):
        adapter.judge_routed(_judge(route, Role.SUPPORT), current_authorization_sha256=_AUTH)
    assert exchange.sent == []


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (
            '{"status":"observed","status":"observed","ref":"ref:bound"}',
            "routed_judge_invalid_json",
        ),
        ('{"status":NaN}', "routed_judge_invalid_json"),
        ('{"status":1e999}', "routed_judge_invalid_json"),
        ('{"status":"observed","ref":"ref:unbound"}', "routed_output_rejected"),
    ],
)
def test_invalid_json_and_unbound_output_never_retried(raw: str, reason: str) -> None:
    exchange = _PinnedExchange(response=lambda tag: _response(tag, raw))
    adapter, route = _routed(Task.SUBSTANTIVE_JUDGMENT, exchange)
    with pytest.raises(LocalModelBadOutput, match=reason):
        adapter.judge_routed(_judge(route), current_authorization_sha256=_AUTH)
    assert len(exchange.sent) == 1


def test_provider_errors_are_redacted_and_response_bound_is_checked() -> None:
    exchange = _PinnedExchange(refuse=True)
    adapter, route = _routed(Task.SUBSTANTIVE_JUDGMENT, exchange)
    with pytest.raises(LocalModelUnavailable, match=r"^routed_transport_unavailable$"):
        adapter.judge_routed(_judge(route), current_authorization_sha256=_AUTH)
    assert not exchange.sent
    exchange.refuse = False
    exchange.response = lambda tag: b"x" * (1024 * 1024 + 1)
    with pytest.raises(LocalModelBadOutput, match=r"^routed_response_bound$"):
        adapter.judge_routed(_judge(route), current_authorization_sha256=_AUTH)
    assert len(exchange.sent) == 1


def test_truncated_tool_response_and_validator_exception_fail_cleanly() -> None:
    def validator(request: RoutedJudgeRequest, result: Mapping[str, object]) -> bool:
        raise ValueError(request.user)

    exchange = _PinnedExchange()
    adapter, route = _routed(Task.SUBSTANTIVE_JUDGMENT, exchange, acceptance=validator)
    with pytest.raises(LocalModelBadOutput, match=r"^routed_output_rejected$"):
        adapter.judge_routed(_judge(route), current_authorization_sha256=_AUTH)
    for key, value in (("done_reason", "length"), ("done", False)):

        def response(tag: str, *, k: str = key, v: str | bool = value) -> bytes:
            return json.dumps({**json.loads(_response(tag)), k: v}).encode()

        exchange.response = response
        with pytest.raises(LocalModelBadOutput, match="routed_judge_incomplete"):
            adapter.judge_routed(_judge(route), current_authorization_sha256=_AUTH)
    exchange.response = lambda tag: json.dumps(
        {
            **json.loads(_response(tag)),
            "message": {"role": "assistant", "tool_calls": [{"call": "x"}]},
        }
    ).encode()
    with pytest.raises(LocalModelBadOutput, match="routed_judge_incomplete"):
        adapter.judge_routed(_judge(route), current_authorization_sha256=_AUTH)
    assert len(exchange.sent) == 4


def test_embedding_is_same_space_without_truncation_and_strict_vectors() -> None:
    exchange = _PinnedExchange(
        response=lambda tag: json.dumps({"model": tag, "embeddings": [[3, 4]]}).encode()
    )
    adapter, route = _routed(Task.EMBEDDING, exchange)
    request = RoutedEmbedRequest(route, _AUTH, 11.0, ("bound",))
    result = adapter.embed_routed(request, current_authorization_sha256=_AUTH)
    assert result.result.vectors == ((0.6, 0.8),)
    assert result.result.truncated == (False,)
    assert result.qualification.model_digest == _EMBEDDER.digest
    assert exchange.sent[0][1:] == (
        "/api/embed",
        _EMBEDDER.tag,
        10.8,
        {
            "model": _EMBEDDER.tag,
            "input": ["bound"],
            "truncate": False,
            "options": {"num_ctx": 512},
        },
    )
    with pytest.raises(LocalModelBadOutput, match="routed_input_bound"):
        adapter.embed_routed(
            replace(request, texts=("x" * 513,)), current_authorization_sha256=_AUTH
        )
    assert len(exchange.sent) == 1
    for vector in (["3", "4"], [True, False], [1e300, 1e300]):

        def response(tag: str, *, v: tuple[object, ...] = tuple(vector)) -> bytes:
            return json.dumps({"model": tag, "embeddings": [v]}).encode()

        exchange.response = response
        with pytest.raises(LocalModelBadOutput, match="routed_embed_invalid_vector"):
            adapter.embed_routed(request, current_authorization_sha256=_AUTH)


def test_visual_requires_separate_current_source_binding() -> None:
    png = grayscale_png(b"\x00", 1, 1)
    binding = VisualBinding(
        "principal",
        VisualSource.NOTEBOOK,
        "object",
        "version-v1",
        "page-id",
        VisualLocator(1),
        hashlib.sha256(png).hexdigest(),
        _AUTH,
    )
    checked = validate_local_model_visual(png, mime="image/png", presented=binding, current=binding)
    exchange = _PinnedExchange()
    adapter, route = _routed(Task.VISUAL_OBSERVATION, exchange)
    request = replace(_judge(route, Role.VISION), image=checked)
    for current in (None, replace(binding, source_version_id="version-v2")):
        with pytest.raises(LocalModelBadOutput, match="routed_image_unverified"):
            adapter.judge_routed(
                request, current_authorization_sha256=_AUTH, current_visual_binding=current
            )
    assert not exchange.sent
    answer = adapter.judge_routed(
        request, current_authorization_sha256=_AUTH, current_visual_binding=binding
    )
    assert answer.qualification.role is Role.VISION
    messages = exchange.sent[0][4]["messages"]
    assert isinstance(messages, list)
    assert messages[1]["images"] == [base64.b64encode(png).decode("ascii")]


@dataclass
class _OfflineLegacyOpener:
    requested: list[tuple[str, dict[str, object]]] = field(default_factory=list)

    def open(self, request: Request, *, timeout: float) -> BytesIO:
        assert timeout > 0
        raw_body = request.data
        assert raw_body is None or isinstance(raw_body, bytes)
        body = json.loads(raw_body) if raw_body else {}
        self.requested.append((request.full_url, body))
        value: dict[str, object]
        if request.full_url.endswith("/api/embed"):
            value = {"embeddings": [[3.0, 4.0]]}
        elif request.full_url.endswith("/api/version"):
            value = {"version": _RUNTIME}
        else:
            value = json.loads(_response(_JUDGE.tag))
        return BytesIO(json.dumps(value).encode())


def test_legacy_default_wire_and_envelopes_are_unchanged_without_routed_provider() -> None:
    fake = _OfflineLegacyOpener()
    adapter = OllamaLocalModel(
        base_url=_ORIGIN,
        embed_model=_EMBEDDER.tag,
        judge_model=_JUDGE.tag,
        timeout_s=3,
        opener=cast(OpenerDirector, fake),
    )
    embed = adapter.embed(EmbedRequest(("legacy",), "index"))
    judge = adapter.judge(JudgeRequest("task", "v1", "system", "user", None, 10))
    assert embed.vectors == ((0.6, 0.8),) and embed.model == _EMBEDDER.tag
    assert judge.model == _JUDGE.tag and judge.runtime_version == _RUNTIME
    assert judge.output == {"status": "observed", "ref": "ref:bound"}
    assert fake.requested == [
        (
            f"{_ORIGIN}/api/embed",
            {
                "model": _EMBEDDER.tag,
                "input": ["legacy"],
                "truncate": True,
                "options": {"num_ctx": 8192},  # WP-PDI-20e corrective 2
            },
        ),
        (
            f"{_ORIGIN}/api/chat",
            {
                "model": _JUDGE.tag,
                "messages": [
                    {"role": "system", "content": "system"},
                    {"role": "user", "content": "user"},
                ],
                "format": "json",
                "think": "low",
                "stream": False,
                "options": {"temperature": 0.0, "num_ctx": 8192},
            },
        ),
        (f"{_ORIGIN}/api/version", {}),
    ]

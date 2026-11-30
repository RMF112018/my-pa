"""WP-MS3: the two mail status override writes at the canonical boundary (FAST).

D0 section 6, Manager rulings Q1, Q9, Q15: the 2 names are declared,
dispatched, built and published as additive writes under
`communications_status_authoring` only; scopeless, not operator-only,
idempotent (and client-bound) remotely; `DATA_CONDITIONAL` on the
`COMMUNICATIONS` prerequisite at `chatllm-data-v22`. With
`MY_PA_COMMUNICATIONS_ENABLED` off every one is withheld and answers
`unsupported`; on, a set answers the effective status after the override, a
replay its original event, and the refusals name only SafeDetail tokens. Every
value is synthetic; the database evidence is
`tests/database/test_communications_status_overrides.py`.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Final, get_args

import pytest
from tests.communications_status_override_samples import (
    STATUS_OVERRIDE_CAPABILITIES,
    status_override_payloads,
)
from tests.conftest import DEFAULT_LIMITS, Scene, build_service
from tests.contract.test_transport_parity import document
from tests.unit.communications_ingest_fakes import IngestUnitOfWork, unit_of_work_factory
from tests.unit.test_communications_ingest import P
from tests.unit.test_communications_ingest import Scene as IngestScene
from tests.unit.test_communications_status import ALICE, OWNER, imid, pub, rec

from my_pa.adapters.mcp.chatllm_gateway import facade_kind, feature_label
from my_pa.adapters.mcp.tools import TOOLS
from my_pa.adapters.normalization import _BUILDERS, normalize
from my_pa.adapters.remote_request import compose_remote_arguments, is_remote_idempotent
from my_pa.application.chatllm_data_profile import (
    ChatLLMCompositionPlanes,
    composed_capabilities,
)
from my_pa.application.commands import (
    ClearCommunicationStatusOverride,
    Command,
    SetCommunicationStatusOverride,
)
from my_pa.application.communications_status import CommunicationsRestatus
from my_pa.application.errors import ErrorCode, InvalidRequestError, SafeDetail
from my_pa.application.service import _HANDLERS, ApplicationService
from my_pa.contracts.v1.envelope import ResponseEnvelope
from my_pa.domain.identity.chatllm_capability_policy import (
    CHATLLM_CAPABILITY_POLICY,
    CHATLLM_DATA_PROFILE_VERSION,
    COMMUNICATIONS_DATA_NAMES,
    ChatLLMCapabilityClass,
    ChatLLMCompositionPrerequisite,
)
from my_pa.domain.identity.operation import (
    Capability,
    is_destructive_capability,
    is_operator_only,
    is_write_capability,
    permitted_purposes,
)
from my_pa.domain.identity.principal import Principal, PrincipalKind
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.policy.decision import _SCOPELESS

SET: Final = Capability.COMMUNICATIONS_STATUS_SET_OVERRIDE
CLEAR: Final = Capability.COMMUNICATIONS_STATUS_CLEAR_OVERRIDE
WRITES: Final = (SET, CLEAR)
NOW: Final = datetime(2026, 11, 30, 12, tzinfo=UTC)
OPERATOR: Final = Principal(P, PrincipalKind.OPERATOR, authenticated=True)
STRANGER: Final = Principal("prn_msovstranger0001", PrincipalKind.OPERATOR, authenticated=True)


# ---- declaration, policy and publication ---------------------------------------------------


def test_the_two_are_declared_dispatched_built_and_published_as_writes() -> None:
    assert [c.value for c in WRITES] == [
        "communications.status.set_override",
        "communications.status.clear_override",
    ]
    assert frozenset(WRITES) == STATUS_OVERRIDE_CAPABILITIES
    assert frozenset(WRITES) <= COMMUNICATIONS_DATA_NAMES
    commands = {member.capability: member for member in get_args(Command.__value__)}
    assert commands[SET] is SetCommunicationStatusOverride
    assert commands[CLEAR] is ClearCommunicationStatusOverride
    tools = {tool.name: tool for tool in TOOLS}
    for capability in WRITES:
        assert _HANDLERS[capability].__name__ == "_communications_status_override"
        assert capability in _BUILDERS
        assert permitted_purposes(capability) == {Purpose.COMMUNICATIONS_STATUS_AUTHORING}
        assert capability in _SCOPELESS
        assert is_write_capability(capability)
        assert not is_destructive_capability(capability)
        assert not is_operator_only(capability)
        assert is_remote_idempotent(capability)
        annotations = tools[capability.value].annotations
        assert annotations is not None and annotations.read_only_hint is False
        assert facade_kind(capability) == "write"
        assert feature_label(capability.value) == "communications"
    users = {
        c for c in Capability if Purpose.COMMUNICATIONS_STATUS_AUTHORING in permitted_purposes(c)
    }
    assert users == set(WRITES)


def test_chatllm_classifies_the_two_conditional_on_communications() -> None:
    assert CHATLLM_DATA_PROFILE_VERSION == "chatllm-data-v22"
    for capability in WRITES:
        policy = CHATLLM_CAPABILITY_POLICY[capability]
        assert policy.classification is ChatLLMCapabilityClass.DATA_CONDITIONAL
        assert policy.composition_prerequisite is ChatLLMCompositionPrerequisite.COMMUNICATIONS
    base: dict[str, bool] = {
        "managed_documents": False,
        "relationship_intelligence": False,
        "relationship_intelligence_writes": False,
        "relationship_memory": False,
        "constraints": True,
    }
    everything = frozenset(Capability)
    off = composed_capabilities(everything, ChatLLMCompositionPlanes(**base))
    on = composed_capabilities(everything, ChatLLMCompositionPlanes(**base, communications=True))
    assert not off & set(WRITES)
    assert set(WRITES) <= on


def test_the_tool_schemas_publish_the_section_6_bounds() -> None:
    tools = {tool.name: tool.input_schema["properties"]["payload"] for tool in TOOLS}
    set_schema, clear_schema = tools[SET.value], tools[CLEAR.value]
    assert set_schema["properties"]["status"]["enum"] == [
        "replied",
        "forwarded_for_action",
        "forwarded_for_reference",
        "forwarded",
        "waiting_on_me",
        "waiting_on_others",
        "no_action_needed",
    ]
    assert "status" not in clear_schema["properties"]
    for schema in (set_schema, clear_schema):
        assert schema["properties"]["reason"]["maxLength"] == 500
        assert schema["properties"]["message_id"]["pattern"] == "^cmsg_"
        assert schema["additionalProperties"] is False


def test_the_remote_key_is_stamped_client_bound_and_refused_from_the_caller() -> None:
    payload = {
        k: v for k, v in status_override_payloads("remote")[SET].items() if k != "idempotency_key"
    }
    grants = frozenset({(SET, Purpose.COMMUNICATIONS_STATUS_AUTHORING)})

    def key(client: str) -> str:
        composed = compose_remote_arguments(
            capability_name=SET.value,
            arguments={"payload": payload},
            principal=OPERATOR,
            grants=grants,
            authenticated_client_id=client,
        )
        assert composed["purpose"] == "communications_status_authoring"
        return str(composed["payload"]["idempotency_key"])

    assert key("client-a") == key("client-a")
    assert key("client-a") != key("client-b")
    with pytest.raises(InvalidRequestError):
        compose_remote_arguments(
            capability_name=SET.value,
            arguments={"payload": {**payload, "idempotency_key": "mine"}},
            principal=OPERATOR,
            grants=grants,
        )


# ---- the switch -----------------------------------------------------------------------------


def _invoke(
    service: ApplicationService,
    principal: Principal,
    capability: Capability,
    payload: Mapping[str, Any],
    *,
    grants: frozenset[tuple[Capability, Purpose | None]] | None = None,
) -> ResponseEnvelope:
    metadata, command = normalize(
        capability.value, document(capability, principal.principal_id, payload)
    )
    return service.invoke(metadata, command, principal=principal, capability_grants=grants)


def test_switch_off_withholds_the_two_and_answers_unsupported(scene: Scene) -> None:
    service = build_service(scene.world, scene.providers)
    assert not set(WRITES) & service.available_capabilities
    for capability, payload in status_override_payloads("switch").items():
        answer = _invoke(service, scene.principal, capability, payload)
        assert answer.error is not None
        assert answer.error.code is ErrorCode.UNSUPPORTED, capability
        with pytest.raises(Exception) as raised:
            _HANDLERS[capability](service, None, None, None)
        assert type(raised.value).__name__ == "UnsupportedError"


# ---- answers with the switch on -----------------------------------------------------------


def _scene() -> IngestScene:
    scene = IngestScene()
    scene.ingest(
        "a-comms.json",
        pub(
            17,
            [
                rec(1, when="2026-11-17T10:00:00Z"),
                rec(
                    9,
                    folder="sent",
                    sender=OWNER,
                    to=(ALICE,),
                    conv="conv-9",
                    subject="Hello",
                    when="2026-11-16T09:00:00Z",
                ),
            ],
        ),
    )
    CommunicationsRestatus(
        unit_of_work=unit_of_work_factory(scene.world), clock=lambda: NOW
    ).restatus(P)
    return scene


def _service(scene: IngestScene, *, automated: tuple[str, ...] = ()) -> ApplicationService:
    return ApplicationService(
        unit_of_work=lambda: IngestUnitOfWork(scene.world),
        limits=DEFAULT_LIMITS,
        clock=lambda: NOW,
        communications_enabled=True,
        communications_automated_senders=automated,
    )


def _message(scene: IngestScene, n: int) -> str:
    return next(m.message_id for m in scene.world.messages.values() if m.identity_value == imid(n))


def test_set_answers_the_effective_status_and_a_replay_its_event() -> None:
    scene = _scene()
    service = _service(scene)
    payload = {
        "message_id": _message(scene, 1),
        "status": "no_action_needed",
        "reason": "Handled by phone.",
        "idempotency_key": "idk_msovcontract0001",
    }
    answer = _invoke(service, OPERATOR, SET, payload)
    assert answer.error is None and answer.result is not None
    result = answer.result
    assert result["outcome"] == "set"
    assert result["target"] == {"kind": "message", "message_id": payload["message_id"]}
    event = result["event"]
    assert event["action"] == "set" and event["status"] == "no_action_needed"
    assert event["supersedes_event_id"] is None
    status = result["status"]
    assert status["status"] == "no_action_needed" and status["basis"] == "override"
    assert status["override"]["event_id"] == event["event_id"]
    assert status["override"]["reason"] == "Handled by phone."
    assert result["statuses"]["conversation"]["status"] == "no_action_needed"
    (stored,) = scene.world.overrides.values()
    assert stored.correlation_id == answer.correlation_id
    replay = _invoke(service, OPERATOR, SET, payload)
    assert replay.result is not None and replay.result["outcome"] == "replayed"
    assert replay.result["event"] == event
    unchanged = _invoke(service, OPERATOR, SET, {**payload, "idempotency_key": "idk_msov0002"})
    assert unchanged.result is not None and unchanged.result["outcome"] == "unchanged"
    assert unchanged.result["event"] is None
    cleared = _invoke(
        service,
        OPERATOR,
        CLEAR,
        {"message_id": payload["message_id"], "reason": "Back.", "idempotency_key": "idk_msov0003"},
    )
    assert cleared.result is not None and cleared.result["outcome"] == "cleared"
    assert cleared.result["status"]["basis"] != "override"
    assert cleared.result["status"]["override"] is None
    not_set = _invoke(
        service,
        OPERATOR,
        CLEAR,
        {"message_id": payload["message_id"], "reason": "Back.", "idempotency_key": "idk_msov0004"},
    )
    assert not_set.result is not None and not_set.result["outcome"] == "not_set"
    assert len(scene.world.overrides) == 2


def test_refusals_name_only_safe_detail_tokens() -> None:
    scene = _scene()
    service = _service(scene)
    base = {
        "message_id": _message(scene, 1),
        "status": "replied",
        "reason": "Done.",
        "idempotency_key": "idk_msovrefuse0001",
    }
    assert _invoke(service, OPERATOR, SET, base).error is None
    conflict = _invoke(service, OPERATOR, SET, {**base, "status": "forwarded"})
    assert conflict.error is not None and conflict.error.code is ErrorCode.CONFLICT
    assert conflict.error.safe_details == (SafeDetail.IDEMPOTENCY_KEY.value,)
    foreign = _invoke(service, STRANGER, SET, {**base, "idempotency_key": "idk_msov9"})
    assert foreign.error is not None and foreign.error.code is ErrorCode.NOT_FOUND
    with pytest.raises(InvalidRequestError) as raised:
        normalize(SET.value, document(SET, P, {**base, "status": "unknown"}))
    assert raised.value.safe_details == (SafeDetail.STATUS,)
    with pytest.raises(InvalidRequestError) as raised:
        normalize(SET.value, document(SET, P, {**base, "conversation_id": "conv-1"}))
    assert raised.value.safe_details == (SafeDetail.TARGET,)
    rendered = repr([conflict.error, foreign.error])
    assert "Done." not in rendered and base["message_id"] not in rendered


def test_a_remote_caller_without_a_grant_is_refused() -> None:
    scene = _scene()
    service = _service(scene)
    payload = {
        "message_id": _message(scene, 1),
        "status": "replied",
        "reason": "Done.",
        "idempotency_key": "idk_msovgrant0001",
    }
    answer = _invoke(
        service,
        OPERATOR,
        SET,
        payload,
        grants=frozenset({(Capability.COMMUNICATIONS_SEARCH, Purpose.COMMUNICATIONS_READ)}),
    )
    assert answer.error is not None
    assert answer.error.code in {ErrorCode.UNSUPPORTED, ErrorCode.DENIED}
    assert scene.world.overrides == {}

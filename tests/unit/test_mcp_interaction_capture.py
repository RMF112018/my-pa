"""The MCP interaction capture: redaction, caps, outcomes, the recorder, composition.

FAST: no database, no network, no server. Rows are built from synthetic
`CapturedExchange` values, and the middleware is driven with in-process ASGI
callables. Every credential-shaped value is a synthetic marker whose absence
from the whole serialized row is what is asserted.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import io
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Final

import apps.gateway as gateway
import pytest

from my_pa.adapters import mcp_interaction_capture as capture
from my_pa.adapters.mcp.chatllm_gateway import OPERATOR_TOOL, READ_TOOL, WRITE_TOOL
from my_pa.adapters.mcp.remote import MCP_PATH
from my_pa.adapters.mcp_interaction_capture import (
    BODY_CAP_BYTES,
    BUFFER_CEILING_BYTES,
    INTERACTION_COLUMNS,
    OMITTED,
    REDACTED,
    CapturedExchange,
    InteractionRecorder,
    McpInteractionCapture,
    build_interaction_row,
    redact_json,
    redact_text,
)
from my_pa.bootstrap.settings import ENV_PREFIX, Settings, SettingsError, load_settings
from my_pa.infrastructure.persistence import mcp_interactions as store
from tests.unit import redaction_probe as probe

_URL = "postgresql+psycopg://someone@db.invalid:5432/somewhere"
_WHEN = datetime(2026, 10, 11, 12, 0, tzinfo=UTC)
#: The façade invoke tools, as the composition root passes them.
FACADE = frozenset({READ_TOOL, WRITE_TOOL, OPERATOR_TOOL})


def _exchange(
    request: object = None,
    response: object = None,
    *,
    status: int | None = 200,
    raw_request: bytes | None = None,
    raw_response: bytes | None = None,
    request_headers: tuple[tuple[bytes, bytes], ...] = (),
    response_headers: tuple[tuple[bytes, bytes], ...] = (),
    access: object = None,
    request_overflowed: bool = False,
) -> CapturedExchange:
    request_bytes = (
        raw_request
        if raw_request is not None
        else b""
        if request is None
        else json.dumps(request).encode()
    )
    response_bytes = (
        raw_response
        if raw_response is not None
        else b""
        if response is None
        else json.dumps(response).encode()
    )
    return CapturedExchange(
        http_method="POST",
        started_at=_WHEN,
        latency_ms=1.5,
        request_headers=request_headers,
        request_body=request_bytes,
        request_bytes=len(request_bytes),
        request_overflowed=request_overflowed,
        http_status=status,
        response_headers=response_headers,
        response_body=response_bytes,
        response_bytes=len(response_bytes),
        access=access,
    )


def _row(exchange: CapturedExchange, **counters: int) -> dict[str, object]:
    return build_interaction_row(exchange, facade_invoke_tools=FACADE, **counters)


def _serialized(row: Mapping[str, object]) -> str:
    return json.dumps(row, default=str, ensure_ascii=False)


def _call(name: str, arguments: object, request_id: object = 1) -> dict[str, object]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }


def _tool_result(text: str, *, is_error: bool) -> dict[str, object]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {"content": [{"type": "text", "text": text}], "isError": is_error},
    }


# ---- the row contract --------------------------------------------------------


def test_the_row_carries_exactly_the_stores_insert_columns() -> None:
    row = _row(_exchange({"jsonrpc": "2.0", "id": 1, "method": "ping"}))
    assert frozenset(INTERACTION_COLUMNS) == store.INSERT_COLUMNS
    assert frozenset(row) == store.INSERT_COLUMNS
    assert BODY_CAP_BYTES == store.BODY_CAP_BYTES
    assert row["outcome"] in store.OUTCOMES


def test_the_interaction_id_is_the_prefixed_uuid4_hex() -> None:
    first = _row(_exchange())["interaction_id"]
    second = _row(_exchange())["interaction_id"]
    assert isinstance(first, str)
    assert first.startswith("mcpi_") and len(first) == 37
    assert all(c in "0123456789abcdef" for c in first[5:])
    assert first != second


def test_empty_bodies_store_nothing_and_hash_the_empty_string() -> None:
    row = _row(_exchange(status=202))
    empty = hashlib.sha256(b"").hexdigest()
    assert row["request_bytes"] == row["response_bytes"] == 0
    assert row["request_sha256"] == row["response_sha256"] == empty
    assert row["request_body"] is row["response_body"] is None
    assert row["request_body_text"] is row["response_body_text"] is None
    assert row["request_truncated"] is row["response_truncated"] is False
    capture_facts = row["diagnostics"]["capture"]  # type: ignore[index]
    assert capture_facts["request_parse"] == capture_facts["response_parse"] == "empty"
    assert row["outcome"] == "ok"


def test_a_body_the_app_never_read_is_not_captured_rather_than_empty() -> None:
    row = _row(_exchange(status=401, request_overflowed=True))
    assert row["diagnostics"]["capture"]["request_parse"] == "not_captured"  # type: ignore[index]
    assert row["diagnostics"]["capture"]["request_hash_scope"] == "redacted_prefix"  # type: ignore[index]
    assert row["request_sha256"] == hashlib.sha256(b"").hexdigest()
    assert row["request_body_text"] is None
    assert row["request_truncated"] is False


# ---- headers -----------------------------------------------------------------


def test_only_allowlisted_headers_are_stored_and_credentials_never_are() -> None:
    headers = (
        (b"authorization", b"Bearer MARKERAUTHORIZATION"),
        (b"cookie", b"session=MARKERCOOKIE"),
        (b"proxy-authorization", b"Basic MARKERPROXY"),
        (b"x-forwarded-for", b"203.0.113.9"),
        (b"content-type", b"application/json"),
        (b"accept", b"application/json, text/event-stream"),
        (b"mcp-protocol-version", b"2025-06-18"),
        (b"user-agent", b"synthetic-agent/1"),
    )
    row = _row(
        _exchange(
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            request_headers=headers,
            response_headers=((b"set-cookie", b"MARKERSETCOOKIE"),),
        )
    )
    assert row["request_headers"] == {
        "content-type": "application/json",
        "accept": "application/json, text/event-stream",
        "mcp-protocol-version": "2025-06-18",
        "user-agent": "synthetic-agent/1",
    }
    text = _serialized(row)
    for marker in ("MARKERAUTHORIZATION", "MARKERCOOKIE", "MARKERPROXY", "MARKERSETCOOKIE"):
        assert marker not in text
    assert "203.0.113.9" not in text


def test_the_session_header_is_read_from_the_request_or_the_response() -> None:
    from_request = _row(_exchange(request_headers=((b"mcp-session-id", b"sess-1"),)))
    from_response = _row(_exchange(response_headers=((b"mcp-session-id", b"sess-2"),)))
    assert from_request["mcp_session_id"] == "sess-1"
    assert from_response["mcp_session_id"] == "sess-2"
    assert _row(_exchange())["mcp_session_id"] is None


# ---- body redaction ----------------------------------------------------------


@pytest.mark.parametrize(
    "key",
    [
        "authorization",
        "Proxy-Authorization",
        "cookie",
        "Set-Cookie",
        "access_token",
        "refresh-token",
        "ID_TOKEN",
        "token",
        "bearer",
        "client_secret",
        "secret",
        "password",
        "passphrase",
        "api_key",
        "apikey",
        "private_key",
        "signing-key",
        "code_verifier",
        "assertion",
        "client_assertion",
        "session_token",
        "credential",
        "credentials",
    ],
)
def test_every_listed_key_is_redacted_at_any_depth(key: str) -> None:
    document = {"outer": [{"inner": {key: "MARKERSECRETVALUE", "kept": "visible"}}]}
    redacted, count, _ = redact_json(document)
    assert count == 1
    assert "MARKERSECRETVALUE" not in json.dumps(redacted)
    assert redacted["outer"][0]["inner"][key] == REDACTED  # type: ignore[index]
    assert redacted["outer"][0]["inner"]["kept"] == "visible"  # type: ignore[index]


def test_a_redacted_key_hides_a_structured_value_whole() -> None:
    redacted, count, _ = redact_json({"credentials": {"user": "MARKERUSER", "n": 7}})
    assert redacted == {"credentials": REDACTED}
    assert count == 1


def test_bearer_and_jwt_runs_are_redacted_inside_any_string() -> None:
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJNQVJLRVIifQ.MARKERSIGNATURE_x-y"
    redacted, count, _ = redact_json(
        {"note": "use Bearer MARKERBEARERTOKEN123 then", "blob": f"jwt={jwt};", "ok": "plain"}
    )
    assert redacted["note"] == f"use Bearer {REDACTED} then"  # type: ignore[index]
    assert redacted["blob"] == f"jwt={REDACTED};"  # type: ignore[index]
    assert redacted["ok"] == "plain"  # type: ignore[index]
    assert count == 2


def test_json_inside_a_text_content_string_is_parsed_and_redacted() -> None:
    envelope = json.dumps({"result": {"refresh_token": "MARKERNESTED", "title": "kept"}})
    row = _row(
        _exchange(
            _call("documents.read", {}),
            _tool_result(envelope, is_error=False),
        )
    )
    body = row["response_body"]
    text = body["result"]["content"][0]["text"]  # type: ignore[index]
    assert "MARKERNESTED" not in _serialized(row)
    assert json.loads(text) == {"result": {"refresh_token": REDACTED, "title": "kept"}}
    assert row["diagnostics"]["capture"]["redactions"] == 1  # type: ignore[index]


def test_an_embedded_document_hides_non_string_values_under_redacted_keys() -> None:
    """The embedded-JSON walk, not the `"key": "value"` text pattern, is what hides these.

    Every secret here is a value the string pattern cannot match — an object, a
    number, an array — so this fails if the embedded document is only
    pattern-redacted instead of parsed and walked.
    """
    envelope = json.dumps(
        {
            "credentials": {"user": "MARKERCREDUSER", "n": 7},
            "password": 98765432123,
            "api_key": ["MARKERAPIKEY"],
            "title": "kept",
        }
    )
    row = _row(
        _exchange(
            _call("documents.read", {}),
            _tool_result(envelope, is_error=False),
        )
    )
    serialized = _serialized(row)
    for marker in ("MARKERCREDUSER", "98765432123", "MARKERAPIKEY"):
        assert marker not in serialized
    text = row["response_body"]["result"]["content"][0]["text"]  # type: ignore[index]
    assert json.loads(text) == {
        "credentials": REDACTED,
        "password": REDACTED,
        "api_key": REDACTED,
        "title": "kept",
    }
    assert row["diagnostics"]["capture"]["redactions"] == 3  # type: ignore[index]


def test_an_embedded_document_without_secrets_keeps_its_original_text() -> None:
    original = '{"b": 1,  "a": "spaced"}'
    redacted, count, _ = redact_json({"text": original})
    assert redacted == {"text": original}
    assert count == 0


def test_the_request_arguments_are_redacted_before_storage() -> None:
    row = _row(
        _exchange(
            _call(
                "capture.create",
                {"payload": {"text": "hello", "api_key": "MARKERAPIKEY"}},
            ),
            _tool_result("{}", is_error=False),
        )
    )
    assert "MARKERAPIKEY" not in _serialized(row)
    assert row["request_body"]["params"]["arguments"]["payload"] == {  # type: ignore[index]
        "text": "hello",
        "api_key": REDACTED,
    }


def test_non_json_text_is_redacted_by_pattern() -> None:
    raw = (
        b'garbage {"password": "MARKERPLAIN", "x": 1} '
        b'\\"client_secret\\":\\"MARKERESCAPED\\" '
        b"{'token': 'MARKERREPR'} Bearer MARKERBEARER"
    )
    row = _row(_exchange(raw_request=raw))
    text = row["request_body_text"]
    assert isinstance(text, str)
    for marker in ("MARKERPLAIN", "MARKERESCAPED", "MARKERREPR", "MARKERBEARER"):
        assert marker not in text
    assert '"password": "[REDACTED]"' in text
    assert row["request_body"] is None
    assert row["request_truncated"] is False
    assert row["diagnostics"]["capture"]["request_parse"] == "invalid_json"  # type: ignore[index]
    assert row["request_sha256"] == hashlib.sha256(text.encode()).hexdigest()
    assert row["request_sha256"] != hashlib.sha256(raw).hexdigest()


def test_redact_text_counts_and_keeps_structure() -> None:
    text, count, nul = redact_text('a "Secret" : "v1" b "secret":"v\\"2" c')
    assert text == 'a "Secret" : "[REDACTED]" b "secret":"[REDACTED]" c'
    assert count == 2
    assert nul is False


def test_a_python_repr_echo_in_a_jsonrpc_error_message_is_redacted() -> None:
    row = _row(
        _exchange(
            _call("x", {"password": "MARKERECHO"}),
            {
                "jsonrpc": "2.0",
                "id": 1,
                "error": {"code": -32602, "message": "bad input_value={'password': 'MARKERECHO'}"},
            },
        )
    )
    assert "MARKERECHO" not in _serialized(row)
    assert row["diagnostics"]["jsonrpc_error"]["code"] == -32602  # type: ignore[index]


def test_metadata_columns_are_redacted_and_bounded() -> None:
    row = _row(_exchange({"jsonrpc": "2.0", "id": "Bearer MARKERID", "method": "m" * 1000}))
    assert row["jsonrpc_id"] == f"Bearer {REDACTED}"
    assert row["jsonrpc_method"] == "m" * 256


# ---- caps, truncation, hashing ----------------------------------------------


def test_a_json_body_within_the_cap_is_stored_as_json() -> None:
    request = {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"pad": "x" * 1000}}
    row = _row(_exchange(request))
    raw = json.dumps(request).encode()
    assert row["request_body"] == request
    assert row["request_body_text"] is None
    assert row["request_truncated"] is False
    assert row["request_bytes"] == len(raw)
    compact = json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode()
    assert row["request_sha256"] == hashlib.sha256(compact).hexdigest()
    assert row["diagnostics"]["capture"]["request_hash_scope"] == "redacted_full"  # type: ignore[index]


def test_the_stored_digest_is_of_the_redacted_body_never_the_raw_one() -> None:
    """A stored hash must not be an oracle for a credential the redaction removed."""
    request = {"jsonrpc": "2.0", "id": 1, "params": {"password": "MARKERORACLE", "n": 1}}
    raw = json.dumps(request, separators=(",", ":")).encode()
    row = _row(_exchange(raw_request=raw))
    redacted = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "params": {"password": REDACTED, "n": 1}},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode()
    assert row["request_sha256"] == hashlib.sha256(redacted).hexdigest()
    assert row["request_sha256"] != hashlib.sha256(raw).hexdigest()
    assert row["request_bytes"] == len(raw)


def test_a_json_body_over_the_cap_is_a_truncated_redacted_prefix() -> None:
    pad = "x" * (BODY_CAP_BYTES - 40)
    request = {"pad": pad, "access_token": "T" * 500, "tail": "MARKERTAIL"}
    raw = json.dumps(request).encode()
    row = _row(_exchange(raw_request=raw))
    text = row["request_body_text"]
    assert isinstance(text, str)
    assert len(text.encode()) <= BODY_CAP_BYTES
    assert row["request_body"] is None
    assert row["request_truncated"] is True
    assert "TTTTTTTTTT" not in text
    assert "MARKERTAIL" not in text
    assert row["request_bytes"] == len(raw)
    # The digest covers the redacted body *before* the cap, not the stored prefix.
    full = json.dumps(
        {"pad": pad, "access_token": REDACTED, "tail": "MARKERTAIL"},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode()
    assert row["request_sha256"] == hashlib.sha256(full).hexdigest()
    assert row["request_sha256"] != hashlib.sha256(raw).hexdigest()
    assert row["diagnostics"]["capture"]["request_parse"] == "json"  # type: ignore[index]


def test_a_token_beyond_the_cap_never_appears() -> None:
    raw = b"x" * (BODY_CAP_BYTES + 100) + b" Bearer MARKERBEYOND"
    row = _row(_exchange(raw_request=raw))
    text = row["request_body_text"]
    assert isinstance(text, str)
    assert len(text.encode()) <= BODY_CAP_BYTES
    assert "MARKERBEYOND" not in _serialized(row)
    assert row["request_truncated"] is True


@pytest.mark.parametrize("shape", ["bearer", "jwt", "pair"])
def test_a_token_straddling_the_cap_is_not_stored_in_part(shape: str) -> None:
    secret = "Q" * 400
    token = {
        "bearer": f"Bearer {secret}",
        "jwt": f"eyJ{secret}.eyJ{secret}.{secret}",
        "pair": f'"password": "{secret}"',
    }[shape]
    raw = (b"y" * (BODY_CAP_BYTES - 100)) + token.encode() + b" " + b"z" * 1000
    row = _row(_exchange(raw_request=raw))
    text = row["request_body_text"]
    assert isinstance(text, str)
    assert len(text.encode()) <= BODY_CAP_BYTES
    assert "QQQQ" not in text
    assert row["request_truncated"] is True


def test_truncation_never_splits_a_multibyte_character() -> None:
    raw = ("é" * BODY_CAP_BYTES).encode()  # two bytes each; not JSON
    row = _row(_exchange(raw_request=raw))
    text = row["request_body_text"]
    assert isinstance(text, str)
    assert text == "é" * (BODY_CAP_BYTES // 2)


def test_nul_is_replaced_and_flagged_in_json_and_in_text() -> None:
    json_row = _row(_exchange({"text": "a\u0000b", "k\u0000": 1}))
    assert json_row["request_body"] == {"text": "a�b", "k�": 1}
    assert json_row["diagnostics"]["capture"]["nul_replaced"] is True  # type: ignore[index]
    text_row = _row(_exchange(raw_request=b"not json \x00 here"))
    assert text_row["request_body_text"] == "not json � here"
    assert text_row["diagnostics"]["capture"]["nul_replaced"] is True  # type: ignore[index]
    assert "\x00" not in _serialized(json_row) + _serialized(text_row)


def test_a_lone_surrogate_is_made_encodable() -> None:
    row = _row(_exchange(raw_request=b'{"t": "\\ud800x"}'))
    _serialized(row).encode("utf-8")
    assert row["diagnostics"]["capture"]["nul_replaced"] is True  # type: ignore[index]


# ---- JSON-RPC metadata -------------------------------------------------------


def test_a_canonical_tools_call_names_tool_and_capability() -> None:
    row = _row(_exchange(_call("tasks.list", {}, request_id="abc")))
    assert row["jsonrpc_method"] == "tools/call"
    assert row["jsonrpc_id"] == "abc"
    assert row["tool_name"] == "tasks.list"
    assert row["capability"] == "tasks.list"


@pytest.mark.parametrize("facade", ["my_pa.read", "my_pa.write", "my_pa.operator"])
def test_a_facade_invoke_records_the_canonical_capability(facade: str) -> None:
    row = _row(
        _exchange(_call(facade, {"capability": "tasks.update", "arguments": {}}, request_id=7))
    )
    assert row["tool_name"] == facade
    assert row["capability"] == "tasks.update"
    assert row["jsonrpc_id"] == "7"


def test_describe_and_malformed_facade_calls_fall_back_to_the_tool_name() -> None:
    describe = _row(_exchange(_call("my_pa.describe", {"capability": "x"})))
    malformed = _row(_exchange(_call("my_pa.read", {"capability": 3})))
    assert describe["capability"] == "my_pa.describe"
    assert malformed["capability"] == "my_pa.read"


def test_a_batch_array_is_recorded_as_batch() -> None:
    row = _row(
        _exchange(
            [{"jsonrpc": "2.0", "id": 1, "method": "ping"}],
            [{"jsonrpc": "2.0", "id": 1, "error": {"code": -32600, "message": "no batches"}}],
        )
    )
    assert row["jsonrpc_method"] == "batch"
    assert row["jsonrpc_id"] is None
    assert row["outcome"] == "jsonrpc_error"
    assert row["error_code"] == "-32600"


def test_a_boolean_id_and_a_notification_have_no_id() -> None:
    assert _row(_exchange({"id": True, "method": "m"}))["jsonrpc_id"] is None
    assert _row(_exchange({"method": "m"}))["jsonrpc_id"] is None


def test_the_authenticated_context_is_read_by_duck_type() -> None:
    class Kind:
        value = "operator"

    class Principal:
        principal_id = "prn_synthetic"
        kind = Kind()

    class Access:
        principal = Principal()
        authenticated_client_id = "client-synthetic"

    row = _row(_exchange(access=Access()))
    assert row["oauth_client_id"] == "client-synthetic"
    assert row["principal_id"] == "prn_synthetic"
    assert row["principal_kind"] == "operator"
    anonymous = _row(_exchange())
    assert anonymous["oauth_client_id"] is anonymous["principal_id"] is None


# ---- outcomes and diagnostics -----------------------------------------------


_PROBLEM = {
    "code": "invalid_request",
    "correlation_id": "corr_0123456789abcdef0123456789abcdef",
    "message": "fixed",
    "retry": "after_correction",
    "safe_details": ["status"],
    "allowed_values": [{"detail": "status", "values": ["open", "done"], "truncated": False}],
}


def test_a_successful_tool_call_is_ok_with_the_envelope_correlation() -> None:
    envelope = {"correlation_id": "corr_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "error": None}
    row = _row(_exchange(_call("t", {}), _tool_result(json.dumps(envelope), is_error=False)))
    assert row["outcome"] == "ok"
    assert row["error_code"] is None
    assert row["correlation_id"] == "corr_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    assert row["diagnostics"]["is_error"] is False  # type: ignore[index]
    assert row["diagnostics"]["problem"] is None  # type: ignore[index]


def test_an_envelope_error_is_a_tool_error_with_its_problem() -> None:
    envelope = {"correlation_id": _PROBLEM["correlation_id"], "error": _PROBLEM, "result": None}
    row = _row(_exchange(_call("t", {}), _tool_result(json.dumps(envelope), is_error=True)))
    assert row["outcome"] == "tool_error"
    assert row["error_code"] == "invalid_request"
    assert row["correlation_id"] == _PROBLEM["correlation_id"]
    assert row["diagnostics"]["problem"] == {  # type: ignore[index]
        "code": "invalid_request",
        "correlation_id": _PROBLEM["correlation_id"],
        "safe_details": ["status"],
        "allowed_values": _PROBLEM["allowed_values"],
    }


def test_a_bare_problem_detail_is_a_tool_error() -> None:
    problem = {**_PROBLEM, "code": "unsupported", "safe_details": [], "allowed_values": []}
    row = _row(_exchange(_call("t", {}), _tool_result(json.dumps(problem), is_error=True)))
    assert row["outcome"] == "tool_error"
    assert row["error_code"] == "unsupported"
    assert row["correlation_id"] == _PROBLEM["correlation_id"]


def test_a_jsonrpc_error_records_code_and_message() -> None:
    row = _row(
        _exchange(
            {"jsonrpc": "2.0", "id": 5, "method": "nope"},
            {"jsonrpc": "2.0", "id": 5, "error": {"code": -32601, "message": "Method not found"}},
        )
    )
    assert row["outcome"] == "jsonrpc_error"
    assert row["error_code"] == "-32601"
    assert row["diagnostics"]["jsonrpc_error"] == {  # type: ignore[index]
        "code": -32601,
        "message": "Method not found",
    }


@pytest.mark.parametrize(
    ("status", "token", "outcome"),
    [
        (401, "invalid_token", "auth_refused"),
        (403, "insufficient_scope", "auth_refused"),
        (503, "temporarily_unavailable", "unavailable"),
    ],
)
def test_endpoint_refusals_are_classified_by_their_token(
    status: int, token: str, outcome: str
) -> None:
    row = _row(_exchange(None, {"error": token}, status=status))
    assert row["outcome"] == outcome
    assert row["error_code"] == token
    assert row["diagnostics"]["endpoint_error"] == token  # type: ignore[index]


@pytest.mark.parametrize(
    ("status", "raw", "outcome"),
    [
        (406, b'{"detail": "not acceptable"}', "http_error"),
        (404, b"Not Found", "http_error"),
        (None, b"", "http_error"),
        (503, b"", "unavailable"),
        (200, b"<html>", "unparsed"),
        (202, b"", "ok"),
    ],
)
def test_other_statuses_are_classified(status: int | None, raw: bytes, outcome: str) -> None:
    row = _row(_exchange({"method": "m"}, raw_response=raw, status=status))
    assert row["outcome"] == outcome
    assert row["http_status"] == status


def test_every_outcome_the_classifier_returns_is_one_the_table_accepts() -> None:
    assert set(store.OUTCOMES) == {
        "ok",
        "tool_error",
        "jsonrpc_error",
        "http_error",
        "auth_refused",
        "unavailable",
        "unparsed",
    }


# ---- the recorder ------------------------------------------------------------


def _wait_for(predicate: Any, timeout: float = 5.0) -> None:  # noqa: ANN401
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.01)


def test_a_failed_write_is_counted_reported_by_count_only_and_carried_forward() -> None:
    rows: list[Mapping[str, object]] = []
    failing = [True]

    def sink(row: Mapping[str, object]) -> None:
        if failing[0]:
            raise RuntimeError("database unavailable MARKERDBERROR")
        rows.append(row)

    stderr = io.StringIO()
    recorder = InteractionRecorder(sink, facade_invoke_tools=FACADE, stderr=stderr)
    recorder.start()
    try:
        recorder.submit(_exchange({"method": "m", "password": "MARKERSTDERR"}))
        recorder.submit(_exchange({"method": "m"}))
        _wait_for(lambda: recorder.write_failures == 2)
        failing[0] = False
        recorder.submit(_exchange({"method": "m"}))
        recorder.submit(_exchange({"method": "m"}))
        _wait_for(lambda: len(rows) == 2)
    finally:
        recorder.stop()
    first, second = (row["diagnostics"]["capture"] for row in rows)  # type: ignore[index]
    assert first["write_failures_before"] == 2
    assert second["write_failures_before"] == 0
    report = stderr.getvalue()
    assert report.count("write_failed") == 1  # throttled: first failure only
    assert "write_failures=1" in report
    for marker in ("MARKERSTDERR", "MARKERDBERROR", "mcpi_", "password"):
        assert marker not in report


def test_a_full_queue_drops_counts_and_reports_on_the_next_row() -> None:
    rows: list[Mapping[str, object]] = []
    recorder = InteractionRecorder(
        rows.append, facade_invoke_tools=FACADE, maxsize=1, stderr=io.StringIO()
    )

    def submit_three() -> None:
        for _ in range(3):
            recorder.submit(_exchange())

    # Off the test thread with a bounded wait: a blocking `put` regression must
    # fail here within seconds, not hang the run (the repo has no pytest-timeout).
    submitter = threading.Thread(target=submit_three, daemon=True)
    submitter.start()
    submitter.join(timeout=2.0)
    if submitter.is_alive():
        recorder.start()  # drain so the blocked submitter can finish
        recorder.stop(timeout=2.0)
        pytest.fail("submit blocked on a full queue; it must drop and count instead")
    assert recorder.dropped == 2
    recorder.start()
    try:
        _wait_for(lambda: len(rows) == 1)
        recorder.submit(_exchange())
        _wait_for(lambda: len(rows) == 2)
    finally:
        recorder.stop()
    assert rows[0]["diagnostics"]["capture"]["dropped_before"] == 2  # type: ignore[index]
    assert rows[1]["diagnostics"]["capture"]["dropped_before"] == 0  # type: ignore[index]


def test_a_row_builder_failure_is_a_capture_error_not_a_crash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows: list[Mapping[str, object]] = []
    recorder = InteractionRecorder(rows.append, facade_invoke_tools=FACADE, stderr=io.StringIO())

    def broken(*_args: object, **_kwargs: object) -> dict[str, object]:
        raise ValueError("builder broke")

    monkeypatch.setattr(capture, "build_interaction_row", broken)
    recorder.start()
    try:
        recorder.submit(_exchange())
        _wait_for(lambda: recorder.capture_errors == 1)
        monkeypatch.undo()
        recorder.submit(_exchange())
        _wait_for(lambda: len(rows) == 1)
    finally:
        recorder.stop()


def test_stop_is_bounded_even_when_the_sink_is_slow() -> None:
    release = threading.Event()

    def slow(_row: Mapping[str, object]) -> None:
        release.wait(5)

    recorder = InteractionRecorder(slow, facade_invoke_tools=FACADE, stderr=io.StringIO())
    recorder.start()
    for _ in range(5):
        recorder.submit(_exchange())
    began = time.monotonic()
    recorder.stop(timeout=0.2)
    elapsed = time.monotonic() - began
    release.set()
    assert elapsed < 1.5
    assert recorder.dropped >= 1  # what was left in the queue is counted, not lost silently
    recorder.submit(_exchange())
    assert recorder.dropped >= 2  # offered after stop


def test_stop_drains_what_is_queued() -> None:
    rows: list[Mapping[str, object]] = []
    recorder = InteractionRecorder(rows.append, facade_invoke_tools=FACADE, stderr=io.StringIO())
    for _ in range(20):
        recorder.submit(_exchange())
    recorder.start()
    recorder.stop(timeout=5)
    assert len(rows) == 20
    assert recorder.dropped == 0


def test_the_writer_is_one_daemon_thread() -> None:
    recorder = InteractionRecorder(lambda _row: None, facade_invoke_tools=FACADE)
    before = {thread.ident for thread in threading.enumerate()}
    recorder.start()
    recorder.start()
    try:
        added = [t for t in threading.enumerate() if t.ident not in before]
        assert len(added) == 1
        assert added[0].daemon is True
    finally:
        recorder.stop()


# ---- the middleware ----------------------------------------------------------


class _Collector:
    """A recorder stand-in that keeps what it is handed."""

    def __init__(self) -> None:
        self.exchanges: list[CapturedExchange] = []
        self.errors = 0
        self.stopped = False

    def submit(self, exchange: CapturedExchange) -> None:
        self.exchanges.append(exchange)

    def note_capture_error(self) -> None:
        self.errors += 1

    def stop(self, timeout: float = 2.0) -> None:
        self.stopped = True


def _drive(
    app: Any,  # noqa: ANN401
    path: str,
    chunks: list[bytes],
    *,
    scope_type: str = "http",
) -> tuple[list[dict[str, object]], dict[str, object]]:
    pending = [
        {"type": "http.request", "body": chunk, "more_body": index < len(chunks) - 1}
        for index, chunk in enumerate(chunks)
    ]
    sent: list[dict[str, object]] = []
    scope: dict[str, object] = {
        "type": scope_type,
        "path": path,
        "method": "POST",
        "headers": [(b"content-type", b"application/json")],
    }

    async def receive() -> dict[str, object]:
        return pending.pop(0) if pending else {"type": "http.disconnect"}

    async def send(message: dict[str, object]) -> None:
        sent.append(message)

    asyncio.run(app(scope, receive, send))
    return sent, scope


def _echo_app(response: bytes = b'{"ok":true}', status: int = 200) -> Any:  # noqa: ANN401
    async def app(scope: Any, receive: Any, send: Any) -> None:  # noqa: ANN401
        while True:
            message = await receive()
            if not message.get("more_body"):
                break
        scope.setdefault("state", {})["remote_mcp_access"] = "ACCESS"
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": response[:3], "more_body": True})
        await send({"type": "http.response.body", "body": response[3:]})

    return app


def test_only_the_mcp_path_is_captured_and_others_pass_untouched() -> None:
    collector = _Collector()
    seen: list[tuple[object, object]] = []

    async def inner(scope: Any, receive: Any, send: Any) -> None:  # noqa: ANN401
        seen.append((receive, send))

    wrapped = McpInteractionCapture(inner, collector, path=MCP_PATH)  # type: ignore[arg-type]
    for path in ("/token", "/authorize", "/healthz", "/readyz", "/mcp/", "/.well-known/x"):
        _drive(wrapped, path, [b"{}"])
    assert collector.exchanges == []
    assert all(callable(receive) and receive.__name__ == "receive" for receive, _ in seen)
    assert all(send.__name__ == "send" for _, send in seen)  # type: ignore[attr-defined]


def test_the_tee_passes_every_message_unchanged_and_records_the_whole_body() -> None:
    collector = _Collector()
    body = b'{"jsonrpc":"2.0","id":1,"method":"ping"}'
    direct, _ = _drive(_echo_app(), "/mcp", [body[:10], body[10:]])
    sent, scope = _drive(
        McpInteractionCapture(_echo_app(), collector, path=MCP_PATH),  # type: ignore[arg-type]
        "/mcp",
        [body[:10], body[10:]],
    )
    assert sent == direct
    (exchange,) = collector.exchanges
    assert exchange.request_body == body
    assert exchange.request_bytes == len(body)
    assert exchange.response_body == b'{"ok":true}'
    assert exchange.http_status == 200
    assert exchange.access == "ACCESS"
    assert exchange.latency_ms >= 0
    assert exchange.started_at.tzinfo is not None
    assert scope["state"] == {"remote_mcp_access": "ACCESS"}


def test_a_body_past_the_buffer_ceiling_is_counted_whole_and_hashed_as_a_prefix() -> None:
    collector = _Collector()
    chunk = b"z" * (1024 * 1024)
    chunks = [chunk] * 16 + [b"tail-bytes"]
    _drive(McpInteractionCapture(_echo_app(), collector, path=MCP_PATH), "/mcp", chunks)  # type: ignore[arg-type]
    (exchange,) = collector.exchanges
    whole = b"".join(chunks)
    assert exchange.request_bytes == len(whole)
    assert len(exchange.request_body) == BUFFER_CEILING_BYTES
    assert exchange.request_overflowed is True
    row = _row(exchange)
    assert row["request_truncated"] is True
    assert row["diagnostics"]["capture"]["request_parse"] == "not_captured"  # type: ignore[index]
    assert row["diagnostics"]["capture"]["request_hash_scope"] == "redacted_prefix"  # type: ignore[index]
    assert row["request_sha256"] == hashlib.sha256(b"z" * BUFFER_CEILING_BYTES).hexdigest()


def test_a_partly_read_body_under_the_ceiling_is_truncated_and_hashed_as_a_prefix() -> None:
    """The app stops reading (or the client goes away) before `more_body` ends.

    Small, so nothing overflowed the buffer: only "never completed" marks the
    body as partial, and that alone must make it a truncated prefix.
    """
    collector = _Collector()
    first = b'{"jsonrpc":"2.0","id":1,'

    async def reads_once(scope: Any, receive: Any, send: Any) -> None:  # noqa: ANN401
        await receive()
        await send({"type": "http.response.start", "status": 400, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    _drive(
        McpInteractionCapture(reads_once, collector, path=MCP_PATH),  # type: ignore[arg-type]
        "/mcp",
        [first, b'"method":"ping"}'],
    )
    (exchange,) = collector.exchanges
    assert exchange.request_bytes == len(first) < BODY_CAP_BYTES
    assert exchange.request_overflowed is True
    row = _row(exchange)
    assert row["request_truncated"] is True
    assert row["request_body"] is None
    assert row["request_body_text"] == first.decode()
    capture_facts = row["diagnostics"]["capture"]  # type: ignore[index]
    assert capture_facts["request_parse"] == "not_captured"
    assert capture_facts["request_hash_scope"] == "redacted_prefix"
    assert row["request_sha256"] == hashlib.sha256(first).hexdigest()


def test_a_failing_tee_leaves_the_exchange_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    collector = _Collector()

    def explode(*_args: object) -> None:
        raise RuntimeError("tee broke")

    direct, _ = _drive(_echo_app(), "/mcp", [b"{}"])
    monkeypatch.setattr(capture._Exchange, "on_response", explode)
    monkeypatch.setattr(capture._Exchange, "on_request", explode)
    sent, _ = _drive(McpInteractionCapture(_echo_app(), collector, path=MCP_PATH), "/mcp", [b"{}"])  # type: ignore[arg-type]
    assert sent == direct
    assert collector.errors == 1
    assert collector.exchanges == []


def test_a_failing_start_passes_the_request_through(monkeypatch: pytest.MonkeyPatch) -> None:
    collector = _Collector()

    def explode(self: object, scope: object) -> None:
        raise RuntimeError("start broke")

    monkeypatch.setattr(capture._Exchange, "__init__", explode)
    direct, _ = _drive(_echo_app(), "/mcp", [b"{}"])
    sent, _ = _drive(McpInteractionCapture(_echo_app(), collector, path=MCP_PATH), "/mcp", [b"{}"])  # type: ignore[arg-type]
    assert sent == direct
    assert collector.errors == 1


def test_an_app_exception_still_records_and_still_propagates() -> None:
    collector = _Collector()

    async def broken(scope: Any, receive: Any, send: Any) -> None:  # noqa: ANN401
        await receive()
        raise LookupError("app broke")

    with pytest.raises(LookupError):
        _drive(McpInteractionCapture(broken, collector, path=MCP_PATH), "/mcp", [b"{}"])  # type: ignore[arg-type]
    (exchange,) = collector.exchanges
    assert exchange.http_status is None
    assert _row(exchange)["outcome"] == "http_error"


def test_lifespan_shutdown_stops_the_recorder_before_the_app_hears_it() -> None:
    collector = _Collector()
    messages = [{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}]
    observed: list[bool] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:  # noqa: ANN401
        for _ in range(2):
            await receive()
            observed.append(collector.stopped)

    async def receive() -> dict[str, object]:
        return messages.pop(0)

    async def send(_message: object) -> None:
        return None

    wrapped = McpInteractionCapture(app, collector, path=MCP_PATH)  # type: ignore[arg-type]
    asyncio.run(wrapped({"type": "lifespan"}, receive, send))
    assert observed == [False, True]
    assert collector.exchanges == []


# ---- configuration and composition ------------------------------------------


def test_the_interaction_log_is_off_by_default_and_parses_as_a_boolean() -> None:
    assert load_settings({f"{ENV_PREFIX}DATABASE_URL": _URL}).mcp_interaction_log_enabled is False
    enabled = load_settings(
        {f"{ENV_PREFIX}DATABASE_URL": _URL, f"{ENV_PREFIX}MCP_INTERACTION_LOG_ENABLED": "true"}
    )
    assert enabled.mcp_interaction_log_enabled is True
    with pytest.raises(SettingsError):
        load_settings(
            {
                f"{ENV_PREFIX}DATABASE_URL": _URL,
                f"{ENV_PREFIX}MCP_INTERACTION_LOG_ENABLED": "maybe",
            }
        )


def test_disabled_the_app_is_returned_unwrapped_with_no_thread_and_no_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("no engine may be built while the log is disabled")

    monkeypatch.setattr(gateway, "create_database_engine", refuse)
    app = _echo_app()
    before = threading.active_count()
    served, close = gateway.with_interaction_log(Settings(database_url=_URL), app)
    assert served is app
    assert threading.active_count() == before
    close()


def test_enabled_the_app_is_wrapped_and_the_closer_stops_and_disposes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built: list[dict[str, object]] = []

    class FakeEngine:
        disposed = False

        def dispose(self) -> None:
            FakeEngine.disposed = True

    def fake_engine(url: object, **kwargs: object) -> FakeEngine:
        built.append({"url": url, **kwargs})
        return FakeEngine()

    monkeypatch.setattr(gateway, "create_database_engine", fake_engine)
    settings = Settings(database_url=_URL, mcp_interaction_log_enabled=True)
    app = _echo_app()
    served, close = gateway.with_interaction_log(settings, app)
    assert isinstance(served, McpInteractionCapture)
    assert served.app is app
    # The composition root is what names the captured route and the façade
    # tools; the adapter imports neither (test_transport_parity).
    assert served.path == MCP_PATH == "/mcp"
    assert (
        served.recorder.facade_invoke_tools
        == frozenset({READ_TOOL, WRITE_TOOL, OPERATOR_TOOL})
        == frozenset({"my_pa.read", "my_pa.write", "my_pa.operator"})
    )
    assert built == [
        {
            "url": settings.parsed_database_url(),
            "statement_timeout_ms": gateway.INTERACTION_LOG_STATEMENT_TIMEOUT_MS,
        }
    ]
    # Rows are built in one worker process that imports only the capture
    # module, bounded per row.
    builder = served.recorder._builder
    assert isinstance(builder, capture.ProcessRowBuilder)
    assert builder._command == capture._WORKER_COMMAND
    assert builder._timeout == gateway.INTERACTION_LOG_ROW_TIMEOUT_SECONDS == 30.0
    assert builder._memory_limit == gateway.INTERACTION_LOG_WORKER_MEMORY_BYTES == 256 * 1024 * 1024
    assert builder.worker_pid is None  # started on the first row, not at composition
    writer = [t for t in threading.enumerate() if t.name == "mcp-interaction-writer"]
    assert writer
    close()
    assert FakeEngine.disposed is True
    _wait_for(lambda: not any(t.is_alive() for t in writer))


def test_mcp_remote_serves_the_wrapped_app_and_closes_the_log_in_its_finally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_mcp_remote` hands uvicorn the capture, not the bare app, and always closes it.

    uvicorn is made to raise, as a signal re-raised after shutdown would, so the
    closer is proven to run on the `finally` path rather than only after a
    clean return; the runtime is closed after it.
    """
    events: list[str] = []
    bare = _echo_app()

    class FakeEngine:
        def dispose(self) -> None:
            events.append("dispose")

    class Runtime:
        principal = None
        service = object()
        file_transfer = None
        work_engine = SimpleNamespace(begin=lambda: None, connect=lambda: None)

        def close(self) -> None:
            events.append("runtime_close")

    settings = SimpleNamespace(
        remote_mcp_enabled=True,
        oauth_authorization_server="https://issuer.invalid",
        oauth_audience="https://resource.invalid",
        oauth_scopes="relationship.read",
        remote_mcp_public_host="mcp.invalid",
        mcp_surface_disabled=False,
        remote_writes_enabled=False,
        oauth_operator_secret=None,
        mcp_interaction_log_enabled=True,
        parsed_database_url=lambda: _URL,
        mcp_database_profiles_enabled=False,
    )
    monkeypatch.setattr(gateway, "load_settings", lambda: settings)
    monkeypatch.setattr(gateway, "build_gateway_runtime", lambda _settings: Runtime())
    monkeypatch.setattr(gateway, "create_database_engine", lambda *_a, **_k: FakeEngine())
    monkeypatch.setattr(
        gateway, "OriginOAuthServer", lambda **_kwargs: SimpleNamespace(introspect=None)
    )
    monkeypatch.setattr(
        gateway, "RemoteAuthenticator", lambda **_kwargs: SimpleNamespace(authenticate=None)
    )
    monkeypatch.setattr(gateway, "build_origin_oauth_routes", lambda *_args, **_kwargs: ())
    monkeypatch.setattr(gateway, "create_remote_mcp_app", lambda *_args, **_kwargs: bare)
    served: list[object] = []
    writers: list[threading.Thread] = []

    def run(app: object, **_kwargs: object) -> None:
        served.append(app)
        writers.extend(t for t in threading.enumerate() if t.name == "mcp-interaction-writer")
        events.append("serve")
        raise RuntimeError("serving stopped by a signal")

    monkeypatch.setattr(gateway.uvicorn, "run", run)
    with pytest.raises(RuntimeError, match="serving stopped by a signal"):
        gateway._mcp_remote(argparse.Namespace(host="127.0.0.1", port=8766))
    (app,) = served
    assert isinstance(app, McpInteractionCapture)
    assert app.app is bare
    assert writers
    assert events == ["serve", "dispose", "runtime_close"]
    _wait_for(lambda: not any(t.is_alive() for t in writers))


# ---- widened redaction (review N1) and the queued-bytes budget (review N2) ----


@pytest.mark.parametrize(
    "key",
    [
        "accessToken",
        "refreshToken",
        "clientSecret",
        "idToken",
        "privateKey",
        "auth_token",
        "oauth_token",
        "github_token",
        "x_api_key",
        "X-Api-Key",
        "db_password",
        "Code Verifier",
        "sessionCookie",
    ],
)
def test_camel_case_spaced_and_suffixed_credential_keys_are_redacted(key: str) -> None:
    redacted, count, _ = redact_json({"wrap": {key: "MARKERWIDE", "kept": 1}})
    assert redacted == {"wrap": {key: REDACTED, "kept": 1}}
    assert count == 1


def test_token_named_fields_that_are_not_credentials_are_kept() -> None:
    document = {"tokens": ["a"], "max_tokens": 5, "token_count": 3, "nextCursor": "c1"}
    redacted, count, _ = redact_json(document)
    assert redacted == document
    assert count == 0


@pytest.mark.parametrize(
    "raw",
    [
        '{"password": 12345, "x": 1',
        '{"token": true, "x": 1',
        '{"accessToken": null, "x": 1',
        '{"github_token": -3.5e2, "x": 1',
        '\\"x_api_key\\": 98765, \\"x\\": 1',
        "{'clientSecret': 424242, 'x': 1",
    ],
)
def test_the_text_path_redacts_scalar_values_and_widened_keys(raw: str) -> None:
    text, count, _ = redact_text(raw)
    for marker in ("12345", "true", "null", "-3.5e2", "98765", "424242"):
        assert marker not in text
    assert REDACTED in text
    assert count == 1


def test_basic_credentials_in_text_are_redacted_and_prose_is_not() -> None:
    text, count, _ = redact_text("sent Basic dXNlcjpwYXNzd29yZA== then a basic setup")
    assert text == f"sent Basic {REDACTED} then a basic setup"
    assert count == 1
    redacted, count, _ = redact_json({"note": "sent basic QWxhZGRpbjpvcGVu here"})
    assert redacted == {"note": f"sent basic {REDACTED} here"}


def test_cookie_header_lines_in_text_are_redacted() -> None:
    text, count, _ = redact_text(
        "GET /\r\nCookie: session=MARKERCOOKIE1; theme=dark\r\n"
        "Set-Cookie: sid=MARKERCOOKIE2; HttpOnly\r\nAccept: */*"
    )
    assert "MARKERCOOKIE" not in text
    assert text.endswith(f"Cookie: {REDACTED}\r\nSet-Cookie: {REDACTED}\r\nAccept: */*")
    assert count == 2
    redacted, _, _ = redact_json({"echo": "cookie: a=MARKERCOOKIE3"})
    assert "MARKERCOOKIE3" not in json.dumps(redacted)


def test_the_queued_bytes_budget_drops_counts_and_is_released_after_a_write() -> None:
    rows: list[Mapping[str, object]] = []
    recorder = InteractionRecorder(
        rows.append, facade_invoke_tools=FACADE, max_queued_bytes=100, stderr=io.StringIO()
    )
    body = {"pad": "x" * 30}
    size = len(json.dumps(body).encode())  # 41 bytes; two fit in 100, three do not
    began = time.monotonic()
    recorder.submit(_exchange(body))
    recorder.submit(_exchange(body))
    recorder.submit(_exchange(body))  # 3 x 41 > 100: dropped, not waited for
    assert time.monotonic() - began < 0.5
    assert recorder.dropped == 1
    assert recorder.queued_bytes == 2 * size
    recorder.start()
    try:
        _wait_for(lambda: len(rows) == 2)
        _wait_for(lambda: recorder.queued_bytes == 0)
        recorder.submit(_exchange(body))
        recorder.submit(_exchange(body))
        _wait_for(lambda: len(rows) == 4)
    finally:
        recorder.stop()
    assert recorder.dropped == 1
    assert recorder.queued_bytes == 0
    assert capture.QUEUED_BYTES_BUDGET == 64 * 1024 * 1024
    assert capture.QUEUED_BYTES_BUDGET >= 2 * BUFFER_CEILING_BYTES


# ---- linear patterns, non-finite JSON, wider coverage (review B1, B2, N1-N4) ----

#: Shape tables and measurement helpers live in `tests/unit/redaction_probe.py`
#: so each linearity probe can also run in a subprocess under a timeout.
_MIB = probe._MIB
_PEM_BEGIN = probe._PEM_BEGIN
_PEM_END = probe._PEM_END
_PEM_CERT_END = probe._PEM_CERT_END
_assert_linear = probe._assert_linear
#: Wall-clock limit for one probe subprocess. Idle, the slowest probe finishes
#: in about 2 s, and under 20 busy loops on 14 cores in about 6 s, so 60 s is a
#: 10x margin; a quadratic regression is cut off here instead of running for
#: minutes (a quadratic `_DOTTED_RUN` ran over 600 s in-process at 1 MiB).
_PROBE_TIMEOUT_SECONDS = 60
_ROOT = Path(__file__).resolve().parents[2]


def _run_probe(kind: str, name: str) -> None:
    """Run one probe of `redaction_probe` in a subprocess, failing within the timeout."""
    environment = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(_ROOT / "src"), str(_ROOT)]),
    }
    began = time.monotonic()
    try:
        done = subprocess.run(  # noqa: S603 - fixed interpreter, fixed module, table keys
            [sys.executable, "-m", "tests.unit.redaction_probe", kind, name],
            cwd=_ROOT,
            env=environment,
            capture_output=True,
            text=True,
            timeout=_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        pytest.fail(
            f"{kind} probe {name!r} did not finish within {_PROBE_TIMEOUT_SECONDS}s "
            f"({time.monotonic() - began:.0f}s): super-linear"
        )
    assert done.returncode == 0, done.stderr[-4000:]


@pytest.mark.parametrize("family", sorted(probe._ADVERSARIAL))
def test_every_redaction_pattern_family_is_linear_on_adversarial_input(family: str) -> None:
    _run_probe("family", family)


def test_an_adversarial_tools_call_body_builds_its_row_quickly() -> None:
    """The reviewer's shape on the full row path: up to a ~450 KB tools/call body.

    Timed like the probes below: a 16x size spread, minimum of three, a ratio
    judged only on a measurable large sample, and the absolute backstop.
    """

    def body(scale: int) -> CapturedExchange:
        arguments = {
            "a": "eyJ" * (3_750 * scale),
            "b": "\\" * (10_000 * scale),
            "c": '\\"token\\":' * (625 * scale),
        }
        return _exchange(_call("tasks.list", arguments))

    exchanges = {1: body(1), 16: body(16)}
    _assert_linear(_row, exchanges.__getitem__, "tools/call row", sizes=(1, 16))
    assert _row(exchanges[16])["outcome"] == "ok"


@pytest.mark.parametrize(
    ("raw", "stored"),
    [
        (b'{"x": NaN, "y": 1}', {"x": "NaN", "y": 1}),
        (b'{"x": Infinity, "y": -Infinity}', {"x": "Infinity", "y": "-Infinity"}),
        (b'{"x": 1e999, "y": 1.5}', {"x": "1e999", "y": 1.5}),
        (b'{"x": -1e999}', {"x": "-1e999"}),
    ],
)
def test_non_finite_numbers_are_kept_as_strings_and_flagged(raw: bytes, stored: object) -> None:
    row = _row(_exchange(raw_request=raw, raw_response=raw))
    assert row["request_body"] == stored
    assert row["response_body"] == stored
    assert row["diagnostics"]["capture"]["non_finite_replaced"] is True  # type: ignore[index]
    # What JSONB will be handed is strict JSON.
    json.dumps(row["request_body"], allow_nan=False)
    assert _row(_exchange({"x": 1.5}))["diagnostics"]["capture"]["non_finite_replaced"] is False  # type: ignore[index]


def test_basic_prose_of_any_case_shape_is_kept() -> None:
    phrase = "Here is basic information about the project and Basic overview"
    text, count, _ = redact_text(phrase)
    assert text == phrase
    assert count == 0


@pytest.mark.parametrize(
    "key",
    [
        "aws_secret_access_key",
        "secretAccessKey",
        "secret_key",
        "accessKey",
        "aws_access_key",
        "authorization_code",
        "authorizationCode",
        "secrets",
        "app_secrets",
        "pwd",
        "passwd",
        "db_passwd",
    ],
)
def test_the_added_credential_keys_are_redacted_in_json_and_in_text(key: str) -> None:
    redacted, count, _ = redact_json({key: "MARKERADDED"})
    assert redacted == {key: REDACTED}
    assert count == 1
    text, count, _ = redact_text(f'{{"{key}": "MARKERADDED", "x": 1')
    assert "MARKERADDED" not in text
    assert count == 1


def test_code_and_domain_code_fields_are_kept() -> None:
    document = {"code": "invalid_request", "status_code": 3, "country_code": "US"}
    assert redact_json(document) == (document, 0, False)
    text = '{"code": "abc", "status_code": "x"} ?code=abc&state=s'
    assert redact_text(text) == (text, 0, False)


def test_a_pem_private_key_block_is_redacted_whole_and_when_cut_off() -> None:
    block = (
        _PEM_BEGIN.format(kind="RSA ")
        + "\nMIIEMARKERPEMBODY\nmore-lines\n"
        + _PEM_END.format(kind="RSA ")
    )
    text, count, _ = redact_text(f"before {block} after")
    assert text == f"before {REDACTED} after"
    assert count == 1
    redacted, _, _ = redact_json({"pem": "x", "note": f"key: {block}"})
    assert "MARKERPEMBODY" not in json.dumps(redacted)
    cut, count, _ = redact_text("head " + _PEM_BEGIN.format(kind="") + "\nMIIEMARKERCUT")
    assert cut == f"head {REDACTED}"
    assert count == 1


def test_query_string_and_form_credentials_are_redacted() -> None:
    text, count, _ = redact_text(
        "grant_type=authorization_code&client_secret=S1&code_verifier=V2"
        "&refresh_token=R3&password=P4&api_key=K5&github_token=G6&code=keep&state=keep"
    )
    assert text == (
        f"grant_type=authorization_code&client_secret={REDACTED}&code_verifier={REDACTED}"
        f"&refresh_token={REDACTED}&password={REDACTED}&api_key={REDACTED}"
        f"&github_token={REDACTED}&code=keep&state=keep"
    )
    assert count == 6


@pytest.mark.parametrize(
    ("cut", "expected"),
    [
        ('{"x": 1, "refresh_token":"ABCDEFGH', '{"x": 1, "refresh_token":"' + REDACTED),
        ('{"x": 1, "apiKey": "ABC\\"DEF', '{"x": 1, "apiKey": "' + REDACTED),
        (
            '"t": "{\\"x\\":1,\\"access_token\\":\\"ABCDEF',
            '"t": "{\\"x\\":1,\\"access_token\\":\\"' + REDACTED,
        ),
    ],
)
def test_a_credential_value_cut_off_by_the_end_of_the_text_is_redacted(
    cut: str, expected: str
) -> None:
    text, count, _ = redact_text(cut)
    assert text == expected
    assert count == 1


def test_a_cut_off_credential_in_an_overflowed_body_never_reaches_the_row() -> None:
    raw = b'{"jsonrpc":"2.0","params":{"refresh_token":"MARKERCUTOFF'
    row = _row(_exchange(raw_request=raw, request_overflowed=True))
    assert "MARKERCUTOFF" not in _serialized(row)


def test_drops_are_reported_count_only_at_the_first_and_then_rate_limited() -> None:
    stderr = io.StringIO()
    recorder = InteractionRecorder(
        lambda _row: None, facade_invoke_tools=FACADE, maxsize=1, stderr=stderr
    )
    for _ in range(4):
        recorder.submit(_exchange({"password": "MARKERDROP"}))
    lines = stderr.getvalue().splitlines()
    assert lines == ["mcp-interaction-log dropped dropped=1 write_failures=0 capture_errors=0"]
    eager = io.StringIO()
    every = InteractionRecorder(
        lambda _row: None,
        facade_invoke_tools=FACADE,
        maxsize=1,
        stderr=eager,
        drop_report_seconds=0.0,
    )
    for _ in range(4):
        every.submit(_exchange())
    assert [line.split()[2] for line in eager.getvalue().splitlines()] == [
        "dropped=1",
        "dropped=2",
        "dropped=3",
    ]
    assert "MARKERDROP" not in stderr.getvalue() + eager.getvalue()
    assert capture.DROP_REPORT_SECONDS == 60.0


def test_every_compiled_pattern_has_probe_shapes() -> None:
    assert {probe._shape_key(name) for name in probe._compiled_patterns()} == set(
        probe._PATTERN_SHAPES
    )


@pytest.mark.parametrize("name", sorted(probe._compiled_patterns()))
def test_every_compiled_pattern_is_linear_on_its_worst_case_shapes(name: str) -> None:
    _run_probe("pattern", name)


@pytest.mark.parametrize("name", sorted(probe._REVIEWER_INPUTS))
def test_the_reviewers_quadratic_inputs_are_linear_through_redact_text(name: str) -> None:
    _run_probe("reviewer", name)


def test_url_userinfo_passwords_are_redacted() -> None:
    text, count, _ = redact_text(
        "dsn postgresql+psycopg://app:MARKERURLPASS@db.example/x and https://example.org/a:b@c"
    )
    assert text == (
        f"dsn postgresql+psycopg://app:{REDACTED}@db.example/x and https://example.org/a:b@c"
    )
    assert count == 1
    redacted, _, _ = redact_json({"url": "ftp://u:MARKERFTP@h"})
    assert redacted == {"url": f"ftp://u:{REDACTED}@h"}


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("Authorization: Token MARKERHDR1", f"Authorization: {REDACTED}"),
        ("authorization: Digest username=x, response=MARKERHDR2", f"authorization: {REDACTED}"),
        ("Proxy-Authorization: Basic MARKERHDR3", f"Proxy-Authorization: {REDACTED}"),
        ("X-Api-Key: MARKERHDR4", f"X-Api-Key: {REDACTED}"),
        ("X-Auth-Token:MARKERHDR5", f"X-Auth-Token: {REDACTED}"),
        ("X-Client-Secret: MARKERHDR6", f"X-Client-Secret: {REDACTED}"),
    ],
)
def test_credential_header_lines_of_any_scheme_are_redacted(line: str, expected: str) -> None:
    text, count, _ = redact_text(f"GET /\r\n{line}\r\nAccept: */*")
    assert text == f"GET /\r\n{expected}\r\nAccept: */*"
    assert count == 1


def test_dotted_credential_keys_are_redacted_on_the_text_path() -> None:
    text, count, _ = redact_text('{"oauth.token": "MARKERDOT1", "a.b.client_secret": 7, "x": 1')
    assert "MARKERDOT1" not in text
    assert '"a.b.client_secret": "[REDACTED]"' in text
    assert count == 2
    form, count, _ = redact_text("oauth.token=MARKERDOT2&x=1")
    assert form == f"oauth.token={REDACTED}&x=1"
    assert count == 1
    redacted, _, _ = redact_json({"oauth.token": "MARKERDOT3"})
    assert redacted == {"oauth.token": REDACTED}


def test_escaped_pairs_keep_deeper_quotes_inside_the_redacted_value() -> None:
    level_one = 'a \\"apiKey\\": \\"AB\\\\\\"CD\\" z'
    text, count, _ = redact_text(level_one)
    assert text == f'a \\"apiKey\\": \\"{REDACTED}\\" z'
    assert count == 1
    level_three = "\\\\\\" + '"token' + "\\\\\\" + '":' + "\\\\\\" + '"MARKERL3' + "\\\\\\" + '" y'
    text, count, _ = redact_text(level_three)
    assert "MARKERL3" not in text
    assert count == 1


def test_a_pgp_private_key_block_and_a_near_miss_end_are_redacted() -> None:
    begin = "-----BEGIN " + "PGP PRIVATE KEY BLOCK-----"
    end = "-----END " + "PGP PRIVATE KEY BLOCK-----"
    text, count, _ = redact_text(f"a {begin}\nMARKERPGP\n{end} b")
    assert text == f"a {REDACTED} b"
    assert count == 1
    near, count, _ = redact_text(_PEM_BEGIN.format(kind="") + "\nMARKERNEAR\n" + _PEM_CERT_END)
    assert near == REDACTED + _PEM_CERT_END
    assert count == 1


# ---- redact before cutting metadata; object keys; colon lines; throttling (review 4) ----

#: A URL whose `@` lands past the 256-character metadata cut.
_STRADDLE = "x" * 230 + " https://u:MARKERMETA9" + "Q" * 40 + "@host"


@pytest.mark.parametrize("column", ["jsonrpc_id", "tool_name", "capability", "header"])
def test_metadata_is_redacted_whole_before_it_is_cut(column: str) -> None:
    if column == "jsonrpc_id":
        exchange = _exchange({"jsonrpc": "2.0", "id": _STRADDLE, "method": "m"})
    elif column == "tool_name":
        exchange = _exchange(_call(_STRADDLE, {}))
    elif column == "capability":
        exchange = _exchange(_call("my_pa.read", {"capability": _STRADDLE, "arguments": {}}))
    else:
        exchange = _exchange(request_headers=((b"user-agent", _STRADDLE.encode()),))
    row = _row(exchange)
    stored = row["request_headers"]["user-agent"] if column == "header" else row[column]  # type: ignore[index]
    assert isinstance(stored, str)
    assert len(stored) <= 256
    assert "MARKERMETA9" not in stored
    assert "MARKERMETA9" not in json.dumps(row["request_headers"]) + str(row["jsonrpc_id"])
    assert stored == ("x" * 230 + f" https://u:{REDACTED}@host")[:256]


@pytest.mark.parametrize(
    "key",
    [
        "https://u:MARKERKEY1@h/x",
        "Bearer MARKERKEY2xyz",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJNQVJLRVJLRVkzIn0.sig",
    ],
)
def test_object_keys_are_redacted_like_strings(key: str) -> None:
    redacted, count, _ = redact_json({"sources": {key: {"n": 1}}, "plain": 1})
    text = json.dumps(redacted)
    assert "MARKERKEY" not in text
    assert "eyJzdWIi" not in text
    assert count == 1
    assert redacted["plain"] == 1  # type: ignore[index]


def test_a_key_inside_an_embedded_document_is_redacted_with_or_without_other_redactions() -> None:
    for extra in ({}, {"token": "t"}):
        inner = json.dumps({"sources": {"https://u:MARKEREMB@h/x": {"n": 1}}, **extra})
        row = _row(_exchange(_call("documents.read", {}), _tool_result(inner, is_error=False)))
        assert "MARKEREMB" not in _serialized(row)


def test_keys_that_collide_after_redaction_keep_every_value() -> None:
    redacted, count, _ = redact_json(
        {
            "Bearer AAAAAAAA": 1,
            "Bearer BBBBBBBB": 2,
            "Bearer CCCCCCCC": 3,
            "Bearer [REDACTED] #2": 4,
        }
    )
    assert redacted == {
        "Bearer [REDACTED]": 1,
        "Bearer [REDACTED] #2": 2,
        "Bearer [REDACTED] #3": 3,
        "Bearer [REDACTED] #2 #2": 4,
    }
    assert count == 3


@pytest.mark.parametrize(
    "line",
    [
        "password: MARKERCOLON1",
        "  api_key: MARKERCOLON2",
        "client_secret:MARKERCOLON3",
        "x_api_key :  MARKERCOLON4 trailing",
        "DB_PASSWORD: MARKERCOLON5",
    ],
)
def test_colon_style_credential_lines_are_redacted(line: str) -> None:
    text, count, _ = redact_text(f"config:\n{line}\nname: kept")
    assert "MARKERCOLON" not in text
    assert text.endswith("\nname: kept")
    assert count == 1


def test_colon_lines_do_not_touch_non_credential_keys() -> None:
    # A mid-line `password: x` *is* redacted, by the bare-pair rule.
    text = "status: open\npassword_hint: kept\nthe password_hint: is a word here"
    assert redact_text(text) == (text, 0, False)


def test_write_failures_are_reported_at_the_first_and_then_rate_limited() -> None:
    def failing(_row: Mapping[str, object]) -> None:
        raise ConnectionError("MARKERDBDOWN")

    stderr = io.StringIO()
    recorder = InteractionRecorder(failing, facade_invoke_tools=FACADE, stderr=stderr)
    recorder.start()
    try:
        for _ in range(5):
            recorder.submit(_exchange({"password": "MARKERFAILROW"}))
        _wait_for(lambda: recorder.write_failures == 5)
    finally:
        recorder.stop()
    assert stderr.getvalue().splitlines() == [
        "mcp-interaction-log write_failed dropped=0 write_failures=1 capture_errors=0"
    ]
    eager = io.StringIO()
    every = InteractionRecorder(
        failing, facade_invoke_tools=FACADE, stderr=eager, drop_report_seconds=0.0
    )
    every.start()
    try:
        for _ in range(3):
            every.submit(_exchange())
        _wait_for(lambda: every.write_failures == 3)
    finally:
        every.stop()
    assert eager.getvalue().count("write_failed") == 3
    assert "MARKER" not in stderr.getvalue() + eager.getvalue()


# ---- rows built in a worker process; metadata/key coverage; capture errors (review 5) ----


def _longest_stall_while(action: Any) -> float:  # noqa: ANN401
    """The longest gap a 1 ms ticker thread sees while `action()` runs, in seconds.

    The ticker sleeps 1 ms and records how late each wake-up is. While another
    thread holds the GIL the ticker cannot run, so the gap is the longest time
    the GIL was held — the time a request on the event loop would have waited.
    """
    stop = threading.Event()
    worst = [0.0]

    def tick() -> None:
        last = time.perf_counter()
        while not stop.is_set():
            time.sleep(0.001)
            now = time.perf_counter()
            worst[0] = max(worst[0], now - last - 0.001)
            last = now

    ticker = threading.Thread(target=tick, daemon=True)
    ticker.start()
    time.sleep(0.05)
    try:
        action()
    finally:
        time.sleep(0.05)
        stop.set()
        ticker.join()
    return worst[0]


#: Measured on the development machine (1, 4 and 16 MiB bodies): in-thread
#: building stalled the ticker 83 ms-1.34 s idle and 0.35-4.1 s under 20 busy
#: loops on 14 cores; the worker process 0.5-1.6 ms idle and at most 35 ms
#: under the same load. 250 ms is 7x above the worst worker stall and far below
#: the in-thread stall for the 16 MiB body this test uses (1.34 s idle).
_STALL_BOUND_SECONDS = 0.25


def test_building_a_16_mib_row_does_not_stall_the_gateway_process() -> None:
    raw = b"plain text " * (16 * 1024 * 1024 // 11)
    rows: list[Mapping[str, object]] = []
    builder = capture.ProcessRowBuilder(timeout_seconds=60.0)
    recorder = InteractionRecorder(
        rows.append, facade_invoke_tools=FACADE, stderr=io.StringIO(), builder=builder
    )
    recorder.start()
    try:
        recorder.submit(_exchange(raw_request=b"{}"))  # start the worker outside the window
        _wait_for(lambda: len(rows) == 1, timeout=60)
        stall = _longest_stall_while(
            lambda: (
                recorder.submit(_exchange(raw_request=raw)),
                _wait_for(lambda: len(rows) == 2, timeout=60),
            )
        )
    finally:
        recorder.stop(timeout=5)
    assert stall < _STALL_BOUND_SECONDS, f"longest stall {stall * 1000:.0f} ms"
    assert rows[1]["request_bytes"] == len(raw)
    assert builder.worker_pid is None


def test_a_worker_timeout_or_crash_drops_the_row_counts_it_and_replaces_the_worker() -> None:
    stderr = io.StringIO()
    rows: list[Mapping[str, object]] = []
    builder = capture.ProcessRowBuilder(timeout_seconds=60.0)
    recorder = InteractionRecorder(
        rows.append, facade_invoke_tools=FACADE, stderr=stderr, builder=builder
    )
    recorder.start()
    try:
        recorder.submit(_exchange({"method": "first"}))
        _wait_for(lambda: len(rows) == 1, timeout=60)
        first_pid = builder.worker_pid
        assert first_pid is not None
        # A worker that crashes over a row. It is stopped first, so that it cannot
        # answer before the crash on a fast or a busy machine.
        os.kill(first_pid, signal.SIGSTOP)
        recorder.submit(_exchange({"method": "crash"}))
        time.sleep(0.5)
        os.kill(first_pid, signal.SIGKILL)
        _wait_for(lambda: recorder.capture_errors == 1, timeout=60)
        # A row of 8 MiB is never built in no time; a small one now and then was.
        builder._timeout = 0.0
        recorder.submit(_exchange(raw_request=b"plain text " * (8 * 1024 * 1024 // 11)))
        _wait_for(lambda: recorder.capture_errors == 2, timeout=60)
        builder._timeout = 60.0
        recorder.submit(_exchange({"method": "after"}))
        _wait_for(lambda: len(rows) == 2, timeout=60)
        assert builder.worker_pid not in {None, first_pid}
    finally:
        recorder.stop(timeout=5)
    assert [row["jsonrpc_method"] for row in rows] == ["first", "after"]
    assert rows[1]["diagnostics"]["capture"]["capture_errors_before"] == 2  # type: ignore[index]
    assert stderr.getvalue().count("log capture_error ") == 1  # throttled
    assert builder.worker_pid is None


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    with contextlib.suppress(ChildProcessError):
        finished, _ = os.waitpid(pid, os.WNOHANG)
        if finished:
            return False
    return True


def test_close_stops_the_worker_and_refuses_new_rows() -> None:
    builder = capture.ProcessRowBuilder(timeout_seconds=60.0)
    row = builder(_exchange({"method": "m"}), facade_invoke_tools=FACADE)
    assert row["jsonrpc_method"] == "m"
    pid = builder.worker_pid
    assert pid is not None
    builder.close()
    _wait_for(lambda: not _pid_alive(pid))
    with pytest.raises(capture.RowBuildFailedError):
        builder(_exchange(), facade_invoke_tools=FACADE)
    assert builder.worker_pid is None


def test_the_worker_builds_the_same_row_as_the_thread() -> None:
    class Kind:
        value = "operator"

    class Principal:
        principal_id = "prn_synthetic"
        kind = Kind()

    class Access:
        principal = Principal()
        authenticated_client_id = "client-synthetic"

    exchange = _exchange(
        _call("my_pa.read", {"capability": "tasks.list", "password": "S"}), access=Access()
    )
    builder = capture.ProcessRowBuilder(timeout_seconds=60.0)
    try:
        remote = builder(exchange, facade_invoke_tools=FACADE, dropped_before=3)
    finally:
        builder.close()
    local = _row(exchange, dropped_before=3)
    for row in (remote, local):
        row.pop("interaction_id")
    assert remote == local


def test_non_string_metadata_is_redacted_structurally() -> None:
    row = _row(
        _exchange(
            {
                "jsonrpc": "2.0",
                "id": {"password": ["MARKERMETAID"]},
                "method": {"token": "MARKERMETHOD"},
            }
        )
    )
    assert row["jsonrpc_id"] == '{"password":"[REDACTED]"}'
    assert row["jsonrpc_method"] == '{"token":"[REDACTED]"}'
    assert "MARKERMETA" not in _serialized(row)


@pytest.mark.parametrize(
    "key",
    [
        "https://u:MARKERCK1@h/x_token",
        "Bearer MARKERCK2xyz token",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJNQVJLRVJDSzMifQ.sig_token",
    ],
)
def test_a_credential_key_has_its_own_text_redacted_too(key: str) -> None:
    redacted, _, _ = redact_json({key: "MARKERVALUE"})
    text = json.dumps(redacted)
    assert "MARKER" not in text
    assert "eyJzdWIi" not in text
    assert list(redacted.values()) == [REDACTED]  # type: ignore[union-attr]


@pytest.mark.parametrize(
    "key", ["passcode", "privateKeyPem", "auth_header", "Authorization-Header"]
)
def test_the_added_exact_keys_are_credential_keys(key: str) -> None:
    assert redact_json({key: "MARKERN2"}) == ({key: REDACTED}, 1, False)
    text, count, _ = redact_text(f'{{"{key}": "MARKERN2", "x": 1')
    assert "MARKERN2" not in text
    assert count == 1


@pytest.mark.parametrize("key", ["pass\x00word", "api\x00_key", "tok\ud800en"])
def test_a_nul_or_surrogate_inside_a_key_does_not_hide_a_credential_key(key: str) -> None:
    redacted, _, replaced = redact_json({key: "MARKERN3"})
    assert "MARKERN3" not in json.dumps(redacted)
    assert replaced is True


def test_capture_errors_are_throttled_and_carried_forward() -> None:
    stderr = io.StringIO()
    rows: list[Mapping[str, object]] = []
    failing = [3]

    def flaky(exchange: CapturedExchange, **options: Any) -> dict[str, object]:  # noqa: ANN401
        if failing[0]:
            failing[0] -= 1
            raise ValueError("MARKERBUILD")
        return capture.build_interaction_row(exchange, **options)

    recorder = InteractionRecorder(
        rows.append, facade_invoke_tools=FACADE, stderr=stderr, builder=flaky
    )
    recorder.start()
    try:
        for _ in range(4):
            recorder.submit(_exchange({"password": "MARKERCE"}))
        _wait_for(lambda: len(rows) == 1)
    finally:
        recorder.stop()
    assert recorder.capture_errors == 3
    assert rows[0]["diagnostics"]["capture"]["capture_errors_before"] == 3  # type: ignore[index]
    assert stderr.getvalue().splitlines() == [
        "mcp-interaction-log capture_error dropped=0 write_failures=0 capture_errors=1"
    ]
    assert "MARKER" not in stderr.getvalue()


# ---- bounded round trip and shutdown, start backoff, more key shapes (review 6) ----

#: A worker that announces itself and then never reads: a send of a body larger
#: than the socket buffer blocks until the worker is killed.
_STUCK_WORKER = (
    sys.executable,
    "-c",
    "import sys, time; from multiprocessing.connection import Connection; "
    "c = Connection(int(sys.argv[1])); c.send(('ready', None)); time.sleep(600)",
)
#: A worker that dies before it announces itself.
_DEAD_WORKER = (sys.executable, "-c", "raise SystemExit(3)")
_SIXTEEN_MIB = b"plain text " * (16 * 1024 * 1024 // 11)


def test_a_worker_that_stops_reading_fails_the_row_within_the_bound_and_is_replaced() -> None:
    stderr = io.StringIO()
    builder = capture.ProcessRowBuilder(timeout_seconds=2.0, worker_command=_STUCK_WORKER)
    recorder = InteractionRecorder(
        lambda _row: None, facade_invoke_tools=FACADE, stderr=stderr, builder=builder
    )
    recorder.start()
    pids: list[int] = []
    try:
        began = time.monotonic()
        recorder.submit(_exchange(raw_request=_SIXTEEN_MIB))
        _wait_for(lambda: builder.worker_pid is not None, timeout=30)
        pids.append(builder.worker_pid)  # type: ignore[arg-type]
        _wait_for(lambda: recorder.capture_errors == 1, timeout=30)
        elapsed = time.monotonic() - began
        assert elapsed < 2.0 + 5.0, f"row failed after {elapsed:.1f}s"
        recorder.submit(_exchange(raw_request=_SIXTEEN_MIB))
        _wait_for(lambda: builder.start_attempts == 2, timeout=30)
        _wait_for(lambda: builder.worker_pid not in {None, pids[0]}, timeout=30)
        pids.append(builder.worker_pid)  # type: ignore[arg-type]
        _wait_for(lambda: recorder.capture_errors == 2, timeout=30)
    finally:
        recorder.stop(timeout=1.0)
    for pid in pids:
        _wait_for(lambda pid=pid: not _pid_alive(pid), timeout=5)


def test_stop_returns_within_its_bound_while_the_writer_is_blocked_sending() -> None:
    builder = capture.ProcessRowBuilder(timeout_seconds=600.0, worker_command=_STUCK_WORKER)
    recorder = InteractionRecorder(
        lambda _row: None, facade_invoke_tools=FACADE, stderr=io.StringIO(), builder=builder
    )
    recorder.start()
    recorder.submit(_exchange(raw_request=_SIXTEEN_MIB))
    _wait_for(lambda: builder.worker_pid is not None, timeout=30)
    pid = builder.worker_pid
    assert pid is not None
    time.sleep(0.5)  # the writer is now blocked in send_bytes
    stopper = threading.Thread(target=recorder.stop, kwargs={"timeout": 1.0}, daemon=True)
    began = time.monotonic()
    stopper.start()
    # stop's bound: its timeout, plus close's brief lock wait and kill wait.
    stopper.join(1.0 + 0.2 + 0.5 + 3.0)
    try:
        assert not stopper.is_alive(), "stop() did not return within its bound"
        assert time.monotonic() - began < 1.0 + 0.2 + 0.5 + 3.0
        _wait_for(lambda: not _pid_alive(pid), timeout=5)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


def test_failed_worker_starts_open_a_breaker_that_backs_off_and_doubles() -> None:
    now = [1000.0]
    stderr = io.StringIO()
    builder = capture.ProcessRowBuilder(
        worker_command=_DEAD_WORKER,
        startup_seconds=10.0,
        breaker_threshold=3,
        breaker_seconds=60.0,
        breaker_max_seconds=900.0,
        clock=lambda: now[0],
        stderr=stderr,
    )

    def attempt() -> None:
        with pytest.raises(capture.RowBuildFailedError):
            builder(_exchange(), facade_invoke_tools=FACADE)

    for _ in range(5):
        attempt()
    assert builder.start_attempts == 3  # rows 4 and 5 failed at once: breaker open
    now[0] += 61
    attempt()
    assert builder.start_attempts == 4  # one trial start after the cool-down
    now[0] += 61
    attempt()
    assert builder.start_attempts == 4  # the failed trial doubled the cool-down to 120 s
    now[0] += 60
    attempt()
    assert builder.start_attempts == 5
    lines = stderr.getvalue().splitlines()
    assert len(lines) >= 1
    assert lines[0].startswith("mcp-interaction-log worker_start_failed start_failures=")
    assert all(line.startswith("mcp-interaction-log worker_start_failed") for line in lines)
    builder.close()


@pytest.mark.parametrize(
    "line",
    [
        'password = "MARKEREQ1"',
        "  db_password=   MARKEREQ2 # comment",
        "client_secret\t=\tMARKEREQ3",
        "API_KEY = MARKEREQ4",
    ],
)
def test_equals_style_credential_lines_are_redacted(line: str) -> None:
    text, count, _ = redact_text(f"[section]\n{line}\nname = kept")
    assert "MARKEREQ" not in text
    assert text.endswith("\nname = kept")
    assert count == 1


def test_bare_unquoted_credential_values_are_redacted() -> None:
    text, count, _ = redact_text("{user: bob, password: MARKERBARE, mode: x}")
    assert text == f"{{user: bob, password: {REDACTED}, mode: x}}"
    assert count == 1


@pytest.mark.parametrize("key", ["api.key", "private.key", "pass​word", "access⁠token"])
def test_dotted_and_invisibly_split_keys_are_credential_keys(key: str) -> None:
    redacted, count, _ = redact_json({key: "MARKERN2KEY", "max_tokens": 5, "api.version": 2})
    assert redacted == {key: REDACTED, "max_tokens": 5, "api.version": 2}
    assert count == 1


def test_the_injected_facade_invoke_tools_are_the_facades_wrapper_tools() -> None:
    """The façade's own catalogue is the source of truth for which tools carry a target.

    Every façade tool whose input schema requires `capability` and `arguments`
    names its canonical target there; the composition root must inject exactly
    that set (re-checked after #327 added the compact operator publication).
    """
    from my_pa.adapters.mcp.chatllm_gateway import DESCRIBE_TOOL, compact_tools

    every = frozenset({DESCRIBE_TOOL, READ_TOOL, WRITE_TOOL, OPERATOR_TOOL})
    wrappers = frozenset(
        tool.name
        for tool in compact_tools(every)
        if {"capability", "arguments"} <= set(tool.input_schema.get("required", ()))
    )
    assert (
        wrappers
        == gateway.FACADE_INVOKE_TOOLS
        == frozenset({"my_pa.read", "my_pa.write", "my_pa.operator"})
    )


# ---- the row worker's address-space cap (review 7) ----

#: Many tiny JSON objects: each costs far more as Python objects than as text
#: (16 MiB of `[{},{},...]` peaked near 882 MiB of address space on Linux).
_EMPTY_OBJECTS_4_MIB = b"[" + b"{}," * (4 * 1024 * 1024 // 3 - 1) + b"{}]"


@pytest.mark.skipif(
    sys.platform != "linux",
    reason="only Linux enforces a lowered RLIMIT_AS; macOS refuses to lower it",
)
def test_a_row_past_the_worker_memory_cap_is_a_capture_error_and_the_worker_is_replaced() -> None:
    stderr = io.StringIO()
    rows: list[Mapping[str, object]] = []
    builder = capture.ProcessRowBuilder(
        timeout_seconds=60.0, memory_limit_bytes=128 * 1024 * 1024, stderr=stderr
    )
    recorder = InteractionRecorder(
        rows.append, facade_invoke_tools=FACADE, stderr=stderr, builder=builder
    )
    recorder.start()
    try:
        recorder.submit(_exchange({"method": "before"}))
        _wait_for(lambda: len(rows) == 1, timeout=60)
        assert builder.memory_limited is True
        first = builder.worker_pid
        recorder.submit(_exchange(raw_request=_EMPTY_OBJECTS_4_MIB))
        _wait_for(lambda: recorder.capture_errors == 1, timeout=60)
        recorder.submit(_exchange({"method": "after"}))
        _wait_for(lambda: len(rows) == 2, timeout=60)
        assert builder.worker_pid not in {None, first}
    finally:
        recorder.stop(timeout=5)
    assert [row["jsonrpc_method"] for row in rows] == ["before", "after"]
    assert builder.start_attempts == 2  # one replacement, no breaker
    assert "worker_start_failed" not in stderr.getvalue()


def test_the_worker_reports_whether_its_memory_cap_is_in_force() -> None:
    builder = capture.ProcessRowBuilder(memory_limit_bytes=256 * 1024 * 1024)
    try:
        builder(_exchange({"method": "m"}), facade_invoke_tools=FACADE)
        assert builder.memory_limited is (sys.platform == "linux")
    finally:
        builder.close()
    uncapped = capture.ProcessRowBuilder()
    try:
        uncapped(_exchange({"method": "m"}), facade_invoke_tools=FACADE)
        assert uncapped.memory_limited is False
    finally:
        uncapped.close()


# ---- files workspace (files-workspace contract section 11, WP5) -------------------

_FILE_TEXT = "Synthetic file body that must never be logged 7f3a"


def _files_call(name: str, arguments: dict[str, object]) -> dict[str, object]:
    return {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }


def _files_result(envelope: dict[str, object]) -> dict[str, object]:
    return {
        "jsonrpc": "2.0",
        "id": 7,
        "result": {
            "content": [{"type": "text", "text": json.dumps(envelope)}],
            "structuredContent": envelope,
            "isError": False,
        },
    }


@pytest.mark.parametrize("facade", [False, True])
def test_the_write_text_argument_is_omitted_from_the_stored_request(facade: bool) -> None:
    payload = {"workspace_id": "mcp", "path": "n.md", "text": _FILE_TEXT}
    request = (
        _files_call(
            WRITE_TOOL, {"capability": "files.write_text", "arguments": {"payload": payload}}
        )
        if facade
        else _files_call("files.write_text", {"payload": payload})
    )
    row = _row(_exchange(request, _files_result({"result": {"replayed": False}})))
    assert row["capability"] == "files.write_text"
    stored = _serialized(row)
    assert _FILE_TEXT not in stored
    assert OMITTED in stored
    assert row["request_sha256"] != hashlib.sha256(json.dumps(request).encode()).hexdigest()


def test_the_preview_text_result_is_omitted_from_the_stored_response() -> None:
    request = _files_call("files.preview", {"payload": {"workspace_id": "mcp", "path": "n.md"}})
    envelope = {"result": {"text": _FILE_TEXT, "binary": False, "next_offset": None}}
    row = _row(_exchange(request, _files_result(envelope)))
    assert row["capability"] == "files.preview"
    assert row["outcome"] == "ok"
    assert _FILE_TEXT not in _serialized(row)


def test_the_meeting_record_text_is_omitted_from_the_stored_response() -> None:
    """PREPLOOP WP1: notes and transcript text answered by `meetings.record.read`."""
    notes, transcript = "Synthetic notes body 4471.", "[00:00:01] A: synthetic line 9902"
    request = _files_call("meetings.record.read", {"payload": {"meeting_ids": ["mtg_x"]}})
    envelope = {
        "result": {
            "meetings": [
                {
                    "meeting_id": "mtg_x",
                    "record_state": "ready",
                    "notes": {"text": notes},
                    "transcript": {"text": transcript, "next_offset": None},
                }
            ],
            "not_found": [],
        }
    }
    row = _row(_exchange(request, _files_result(envelope)))
    assert row["capability"] == "meetings.record.read"
    stored = _serialized(row)
    assert notes not in stored
    assert transcript not in stored


def test_the_semantic_search_snippets_are_omitted_from_the_stored_response() -> None:
    """WP-LMR-2: `knowledge.semantic_search` answers source text (mail, transcript,
    capture) under `snippet` keys -- in `structuredContent` as well as in the
    `TextContent` wrapping -- omitted the same way as `text`."""
    snippet = "Synthetic mail line about the crane 5531"
    request = _files_call("knowledge.semantic_search", {"payload": {"query": "crane", "limit": 5}})
    envelope = {
        "result": {
            "model": "synthetic-embed",
            "searched_kinds": ["communication_message"],
            "excluded_kinds": [],
            "hits": [
                {
                    "source_kind": "communication_message",
                    "source_id": "msg_x",
                    "chunk_no": 0,
                    "score": 0.91,
                    "snippet": snippet,
                    "derived": False,
                }
            ],
            "stale_dropped": 0,
        }
    }
    row = _row(_exchange(request, _files_result(envelope)))
    assert row["capability"] == "knowledge.semantic_search"
    assert row["outcome"] == "ok"
    stored = _serialized(row)
    assert snippet not in stored
    assert OMITTED in stored


@pytest.mark.parametrize("capability", ["prep.plan.read", "prep.plan.refine", "prep.run.read"])
def test_the_prep_texts_are_omitted_from_the_stored_response(capability: str) -> None:
    """PREPLOOP WP2/WP3: plan excerpts, snippets, mail subjects, item titles and rationales."""
    excerpt, subject = "Synthetic excerpt about RFI 7781", "Synthetic subject 6620"
    title, rationale = "Synthetic item title 4410", "Synthetic rationale 3309"
    request = _files_call(capability, {"payload": {"meeting_id": "mtg_x"}})
    envelope = {
        "result": {
            "history_basis": {"occurrences": [{"notes": {"text": excerpt}}]},
            "myp_searches": {
                "semantic": {"results": [{"hits": [{"snippet": excerpt}]}]},
                "keyword": {"results": [{"messages": [{"subject": subject}]}]},
            },
            "runs": [{"items": [{"title": title, "rationale": rationale}]}],
        }
    }
    row = _row(_exchange(request, _files_result(envelope)))
    assert row["capability"] == capability
    stored = _serialized(row)
    for text in (excerpt, subject, title, rationale):
        assert text not in stored
    assert OMITTED in stored


@pytest.mark.parametrize(
    "capability",
    ["prep.review.packet.read", "prep.review.read", "prep.review.disputes", "prep.review.rule"],
)
def test_the_prep_review_texts_are_omitted_from_the_stored_response(capability: str) -> None:
    """PREPLOOP WP4: transcript and notes text, item titles, topics and useful reasons."""
    line, title = "[00:00:05] Synthetic line 5521", "Synthetic item title 7731"
    topic, reason = "Synthetic topic 8812", "Synthetic reason 9903"
    request = _files_call(capability, {"payload": {"lease_id": "plse_x"}})
    envelope = {
        "result": {
            "items": [{"title": title}],
            "transcript": {"text": line},
            "notes": {"text": line},
            "grades": [
                {"unanticipated": [{"topic": topic}], "useful_reasons": [reason]},
            ],
        }
    }
    row = _row(_exchange(request, _files_result(envelope)))
    assert row["capability"] == capability
    stored = _serialized(row)
    for text in (line, title, topic, reason):
        assert text not in stored
    assert OMITTED in stored


def test_the_prep_review_submit_request_texts_are_omitted() -> None:
    """PREPLOOP WP4 N-2: a submitted grade's topics and reasons are never stored."""
    topic, reason = "Synthetic topic 4471", "Synthetic reason 5582"
    request = _files_call(
        "prep.review.submit",
        {
            "payload": {
                "lease_id": "plse_x",
                "verdicts": [],
                "unanticipated": [{"topic": topic, "spans": [{"start": "00:00:01"}]}],
                "useful": 3,
                "useful_reasons": [reason],
            }
        },
    )
    row = _row(_exchange(request, _files_result({"result": {"outcome": "submitted"}})))
    assert row["capability"] == "prep.review.submit"
    stored = _serialized(row)
    for text in (topic, reason):
        assert text not in stored
    assert OMITTED in stored


def test_the_omitted_capabilities_are_exactly_the_content_bearing_ones() -> None:
    """Pins the lists: a new content-bearing capability is added here on purpose."""
    # PREPLOOP WP4 N-2: the submit request carries topic and reason texts.
    # PREPLOOP WP5: a gap report's finds carry the reported document titles.
    # WP-RMNT-1: a notebook submit carries the transcribed handwriting.
    # BWFP WP6: a stage carries whole files as `text`.
    assert (
        frozenset(
            {
                "files.write_text",
                "files.publication.stage",
                "prep.review.submit",
                "prep.gaps.report",
                "notebooks.transcription.submit",
            }
        )
        == capture._TEXT_OMITTED_REQUESTS
    )
    assert (
        frozenset(
            {
                "files.preview",
                "meetings.record.read",
                "knowledge.semantic_search",
                # PREPLOOP WP2/WP3: plans carry excerpts, snippets and subjects;
                # run reads carry the items' titles and rationales.
                "prep.plan.read",
                "prep.plan.refine",
                "prep.run.read",
                # PREPLOOP WP4: the packet carries the transcript, the notes and
                # the item titles; grades carry topics and useful reasons.
                "prep.review.packet.read",
                "prep.review.read",
                "prep.review.disputes",
                "prep.review.rule",
                # PREPLOOP WP5/WP6: gap subjects and query texts, and the
                # transcript quotes a lesson's evidence carries.
                "prep.gaps.due",
                "prep.gaps.search",
                "prep.lessons.list",
                # WP-RMNT-1: the pending list carries Meeting titles; the pages
                # carry the page images and their typed text.
                "notebooks.transcription.pending",
                "notebooks.transcription.pages",
                # WP-ELR-2a: link labels are mail subjects and Meeting titles.
                "knowledge.entity_links.read",
                # WP-PDI-3: passage excerpts and the producer's model summaries.
                "project_documents.search",
                "project_documents.read",
                "project_documents.content_search",
                # WP-NIX-2: register model summaries and corpus passage excerpts.
                "project_documents.register",
                "project_documents.corpus_search",
                # EIX-2: enrichment summaries, topics, notes and fact text.
                "project_documents.facts",
                "project_documents.document",
                # WP-CITE: each citation carries a subject, title or name.
                "records.cite",
            }
        )
        == capture._TEXT_OMITTED_RESPONSES
    )
    assert (
        frozenset(
            {
                "text",
                "snippet",
                "subject",
                "title",
                "rationale",
                "topic",
                "useful_reasons",
                "quote",
                # WP-RMNT-1.
                "data",
                "typed_text",
                "heading",
                "meeting_title",
                "notebook_name",
                "note",
                "person",
                # WP-CITE: a citation's human part is record text.
                "citation",
                "citation_tag",
                "body_for_reading",
                "brief_for_reading",
            }
        )
        == capture._OMITTED_KEYS
    )
    # WP-ELR-2a: `label` is omitted from the entity link read alone.
    # WP-PDI-3: `excerpt` (captured passage text) and `summary` (the producer's
    # model summary) are omitted from the project-document reads alone.
    assert dict(capture._CAPABILITY_OMITTED_KEYS) == {
        "knowledge.entity_links.read": frozenset({"label"}),
        "project_documents.search": frozenset({"summary"}),
        "project_documents.read": frozenset({"excerpt", "summary"}),
        "project_documents.content_search": frozenset({"excerpt"}),
        # WP-NIX-2: the register's model summaries and the corpus search excerpts;
        # EIX-2: plus the enrichment's scope line, topics and each fact's value and
        # condition, and the document read's summary and section notes; EIX-1c:
        # plus `unit`, a model reading evidence items carry on request.
        "project_documents.register": frozenset(
            {"summary", "summary_scope", "topics", "value", "condition", "unit"}
        ),
        "project_documents.corpus_search": frozenset(
            {"excerpt", "summary", "summary_scope", "topics", "value", "condition", "unit"}
        ),
        "project_documents.facts": frozenset(
            {"summary_scope", "topics", "value", "condition", "unit"}
        ),
        "project_documents.document": frozenset(
            {"summary", "notes", "summary_scope", "topics", "value", "condition", "unit"}
        ),
    }
    assert set(capture._CAPABILITY_OMITTED_KEYS) <= capture._TEXT_OMITTED_RESPONSES


# ---- EIX-2: the enrichment reads never store model output or document text ------------

#: One SYNTHETIC sentinel per field EIX-2 serves that is model output or document
#: text; each must be absent from the stored row of every read that serves it.
_EIX2_SENTINELS: Final = {
    "summary": "Synthetic model summary sentinel 9a01",
    "summary_scope": "Based on 61% sentinel 9a02",
    "topics": "synthetic topic sentinel 9a03",
    "notes": "Synthetic section notes sentinel 9a04",
    "subject": "Synthetic fact subject sentinel 9a05",
    "value": "Synthetic fact value sentinel 9a06",
    "quote": "Synthetic quoted passage sentinel 9a07",
    "condition": "if synthetic condition sentinel 9a08",
    "excerpt": "Synthetic passage excerpt sentinel 9a09",
    "citation": "[nas_x/a.pdf | file_a.pdf | sentinel 9a10]",
}


def _eix2_fact() -> dict[str, object]:
    return {
        "fact_id": "f1",
        "kind": "amount",
        "subject": _EIX2_SENTINELS["subject"],
        "value": _EIX2_SENTINELS["value"],
        "unit": None,
        "date": None,
        "condition": _EIX2_SENTINELS["condition"],
        "modality": "stated",
        "polarity": "affirmed",
        "conflict_group": None,
        "citations": [
            {
                "locator": "page 2",
                "quote": _EIX2_SENTINELS["quote"],
                "passage": 2,
                "citation": _EIX2_SENTINELS["citation"],
            }
        ],
        "citation": _EIX2_SENTINELS["citation"],
    }


def _eix2_block() -> dict[str, object]:
    return {
        "status": "enriched",
        "summary": _EIX2_SENTINELS["summary"],
        "summary_scope": _EIX2_SENTINELS["summary_scope"],
        "topics": [_EIX2_SENTINELS["topics"]],
        "facts": [_eix2_fact()],
        "fact_count": 1,
        "label": "model-generated summary and literal facts; verify against cited passages",
    }


def _eix2_payloads() -> dict[str, tuple[dict[str, object], frozenset[str]]]:
    """Per read: a response envelope and the sentinel fields it carries."""
    hit = {
        "drive_id": "nas_x",
        "path": "a.pdf",
        "excerpt": _EIX2_SENTINELS["excerpt"],
        "document": {
            "summary": _EIX2_SENTINELS["summary"],
            "summary_scope": _EIX2_SENTINELS["summary_scope"],
            "enrichment_status": "enriched",
        },
        "facts": [_eix2_fact()],
    }
    fact_fields = frozenset({"subject", "value", "quote", "condition", "citation"})
    section = {
        "chunk_index": 0,
        "notes": _EIX2_SENTINELS["notes"],
        "citations": [{"label": "P1", "citation": _EIX2_SENTINELS["citation"]}],
    }
    return {
        "project_documents.register": (
            {"result": {"records": [{"path": "a.pdf", "enrichment": _eix2_block()}]}},
            fact_fields | {"summary", "summary_scope", "topics"},
        ),
        "project_documents.corpus_search": (
            {"result": {"hits": [hit]}},
            fact_fields | {"summary", "summary_scope", "excerpt"},
        ),
        "project_documents.facts": (
            {
                "result": {
                    "facts": [
                        {
                            **_eix2_fact(),
                            "enrichment": {"summary_scope": _EIX2_SENTINELS["summary_scope"]},
                        }
                    ]
                }
            },
            fact_fields | {"summary_scope"},
        ),
        "project_documents.document": (
            {
                "result": {
                    "enrichment": {**_eix2_block(), "sections": [section]},
                }
            },
            fact_fields | {"summary", "summary_scope", "topics", "notes"},
        ),
    }


_EIX2_CASES: Final = [
    (name, field) for name, (_body, fields) in _eix2_payloads().items() for field in sorted(fields)
]


@pytest.mark.parametrize(("name", "field"), _EIX2_CASES, ids=[f"{n}:{f}" for n, f in _EIX2_CASES])
@pytest.mark.parametrize("facade", [False, True])
def test_the_enrichment_reads_never_store_model_output_or_document_text(
    name: str, field: str, facade: bool
) -> None:
    """EIX-2: every model-written and document string is `private_local`: the
    stored row keeps the shape (ids, kinds, counts) but never the text."""
    envelope, _fields = _eix2_payloads()[name]
    payload = {"project_id": "prj_" + "e1x2" * 8}
    request = (
        _files_call(READ_TOOL, {"capability": name, "arguments": {"payload": payload}})
        if facade
        else _files_call(name, {"payload": payload})
    )
    row = _row(_exchange(request, _files_result(envelope)))
    assert row["capability"] == name
    stored = _serialized(row)
    assert _EIX2_SENTINELS[field] not in stored
    assert OMITTED in stored


# ---- EIX-1c: evidence items and model readings are never stored -------------------------

_EIX1C_SENTINELS: Final = {
    "quote": "Synthetic evidence quote sentinel 1c01",
    "citation": "[nas_x/a.pdf | file_a.pdf | sentinel 1c02]",
    "subject": "Synthetic reading subject sentinel 1c03",
    "value": "Synthetic reading value sentinel 1c04",
    "unit": "synthetic-unit-sentinel-1c05",
    "condition": "if synthetic reading sentinel 1c06",
    "summary": "Synthetic unverified summary sentinel 1c07",
}
#: Fixed text and shape the capture keeps (never document or model text).
_EIX1C_KEPT: Final = (
    "Quotes and locators are the document's own text.",
    "reading_status",
    "page 1c-9",
)


def _eix1c_evidence() -> dict[str, object]:
    """An evidence item with the model's reading (`include_model_reading=true`)."""
    return {
        "fact_id": "f1",
        "kind": "amount",
        "quote": _EIX1C_SENTINELS["quote"],
        "locator": "page 1c-9",
        "citation": _EIX1C_SENTINELS["citation"],
        "citations": [
            {
                "locator": "page 1c-9",
                "quote": _EIX1C_SENTINELS["quote"],
                "passage": 9,
                "citation": _EIX1C_SENTINELS["citation"],
            }
        ],
        "subject": _EIX1C_SENTINELS["subject"],
        "value": _EIX1C_SENTINELS["value"],
        "unit": _EIX1C_SENTINELS["unit"],
        "date": None,
        "condition": _EIX1C_SENTINELS["condition"],
        "modality": "stated",
        "polarity": "affirmed",
        "conflict_group": None,
        "reading": "model",
        "verified": False,
        "reading_status": "unverified",
    }


def _eix1c_payloads() -> dict[str, dict[str, object]]:
    trust = (
        "Quotes and locators are the document's own text. Model readings (summary, "
        "topics, section notes and every fact field but the quote and locator) are "
        "unverified: verify each against its quote."
    )
    labels = {"reading": "model", "verified": False, "reading_status": "unverified"}
    block = {
        "status": "enriched",
        "reason": "unverified_reading",
        "withheld": ["summary"],
        "summary": _EIX1C_SENTINELS["summary"],
        "summary_reading": labels,
        "facts": [],
        "evidence": [_eix1c_evidence()],
    }
    return {
        "project_documents.register": {
            "result": {"records": [{"path": "a.pdf", "enrichment": block}], "trust": trust}
        },
        "project_documents.corpus_search": {
            "result": {
                "hits": [{"path": "a.pdf", "facts": [], "evidence": [_eix1c_evidence()]}],
                "trust": trust,
            }
        },
        "project_documents.facts": {
            "result": {"facts": [], "evidence": [_eix1c_evidence()], "trust": trust}
        },
        "project_documents.document": {"result": {"enrichment": block, "trust": trust}},
    }


#: Only the block-bearing reads' envelopes carry the summary.
_EIX1C_CASES: Final = [
    (name, field)
    for name in sorted(_eix1c_payloads())
    for field in sorted(_EIX1C_SENTINELS)
    if field != "summary" or name in {"project_documents.register", "project_documents.document"}
]


@pytest.mark.parametrize(("name", "field"), _EIX1C_CASES, ids=[f"{n}:{f}" for n, f in _EIX1C_CASES])
def test_evidence_items_and_model_readings_are_never_stored(name: str, field: str) -> None:
    """EIX-1c E7: an evidence item's quote and citation and every model reading it
    carries on request are `private_local`; the fixed trust note, labels, reasons
    and locators are kept."""
    envelope = _eix1c_payloads()[name]
    payload = {"project_id": "prj_" + "e1x2" * 8, "include_model_reading": True}
    row = _row(_exchange(_files_call(name, {"payload": payload}), _files_result(envelope)))
    assert row["capability"] == name
    stored = _serialized(row)
    assert _EIX1C_SENTINELS[field] not in stored
    assert all(kept in stored for kept in _EIX1C_KEPT)


def test_the_entity_link_labels_are_omitted_from_the_stored_response() -> None:
    """WP-ELR-2a: a link's label (a mail subject or Meeting title) is never stored."""
    label = "Synthetic subject label 5521"
    request = _files_call("knowledge.entity_links.read", {"payload": {"entity_id": "ent_x"}})
    envelope = {
        "result": {
            "entity": {"entity_id": "ent_x"},
            "links": [{"source_kind": "communication_message", "role": "sender", "label": label}],
        }
    }
    row = _row(_exchange(request, _files_result(envelope)))
    assert row["capability"] == "knowledge.entity_links.read"
    stored = _serialized(row)
    assert label not in stored
    assert OMITTED in stored


@pytest.mark.parametrize(
    "capability",
    ["project_documents.search", "project_documents.read", "project_documents.content_search"],
)
def test_project_document_excerpts_and_summaries_are_omitted_from_the_stored_response(
    capability: str,
) -> None:
    """WP-PDI-3: captured passage text and the producer's model summary are not stored.

    Each read omits exactly the keys it answers: search the summary, read both,
    content search the excerpt.
    """
    passage, summary = "Synthetic passage words 9911", "Synthetic model summary 9922"
    request = _files_call(capability, {"payload": {"project_id": "prj_x", "query": "q"}})
    envelope = {
        "result": {
            "hits": [
                {
                    "item_id": "I-1",
                    "excerpt": passage,
                    "enrichment": {"summary": {"text": summary}},
                }
            ],
            "passages": [{"locator": "page:1", "excerpt": passage}],
            "current": {"enrichment": {"summary": {"text": summary}}},
        }
    }
    row = _row(_exchange(request, _files_result(envelope)))
    assert row["capability"] == capability
    stored = _serialized(row)
    # The metadata search answers no passage text; only the other two omit it.
    assert (passage in stored) is (capability == "project_documents.search")
    # A summary's own `text` key is omitted by every omitting response anyway.
    assert summary not in stored
    assert "I-1" in stored


def test_a_label_is_kept_in_another_omitting_capabilitys_response() -> None:
    """WP-ELR-2a: `label` is omitted only from `knowledge.entity_links.read`."""
    label = "Synthetic kept label 5522"
    request = _files_call("prep.gaps.due", {"payload": {}})
    envelope = {"result": {"gaps": [{"label": label}]}}
    stored = _serialized(_row(_exchange(request, _files_result(envelope))))
    assert label in stored


@pytest.mark.parametrize("capability", ["prep.gaps.due", "prep.gaps.search", "prep.lessons.list"])
def test_the_prep_gap_and_lesson_texts_are_omitted_from_the_stored_response(
    capability: str,
) -> None:
    """PREPLOOP WP5/WP6: missed subjects, query texts and transcript quotes."""
    subject, query = "Synthetic subject 6611", "Synthetic query 7722"
    quote = "[00:00:09] Synthetic quoted line 8833"
    request = _files_call(capability, {"payload": {"run_id": "prun_x"}})
    envelope = {
        "result": {
            "subjects": [{"text": subject}],
            "sharepoint_queries": [{"query_id": "gq_x", "text": query}],
            "lessons": [{"evidence": [{"kind": "span", "quote": quote}]}],
        }
    }
    row = _row(_exchange(request, _files_result(envelope)))
    assert row["capability"] == capability
    stored = _serialized(row)
    for text in (subject, query, quote):
        assert text not in stored
    assert OMITTED in stored


def test_the_prep_gap_report_request_titles_are_omitted() -> None:
    """PREPLOOP WP5: a reported document's title is never stored."""
    title = "Synthetic document title 9944"
    request = _files_call(
        "prep.gaps.report",
        {
            "payload": {
                "run_id": "prun_x",
                "finds": [{"query_id": "gq_x", "url": "https://example.invalid/a", "title": title}],
            }
        },
    )
    row = _row(_exchange(request, _files_result({"result": {"outcome": "reported"}})))
    assert row["capability"] == "prep.gaps.report"
    assert title not in _serialized(row)
    assert OMITTED in _serialized(row)


def test_a_preview_response_that_is_not_json_is_not_stored() -> None:
    request = _files_call("files.preview", {"payload": {"workspace_id": "mcp", "path": "n.md"}})
    row = _row(_exchange(request, raw_response=_FILE_TEXT.encode()))
    assert _FILE_TEXT not in _serialized(row)
    assert row["response_body_text"] == OMITTED


def test_other_capabilities_keep_their_text_and_the_token_redaction_still_applies() -> None:
    request = _files_call("capture.create", {"payload": {"text": "an ordinary capture"}})
    upload = _files_call("files.upload.begin", {"payload": {"workspace_id": "mcp", "path": "u"}})
    begun = {"result": {"upload_id": "fwupl_synthetic01", "upload_token": "gfwtk_" + "a" * 64}}
    assert "an ordinary capture" in _serialized(_row(_exchange(request, None)))
    row = _serialized(_row(_exchange(upload, _files_result(begun))))
    assert "gfwtk_" + "a" * 64 not in row
    assert REDACTED in row


def _unresolved_request(form: str, call: dict[str, object]) -> tuple[bytes, bool]:
    """`call` as a request body whose capability the row builder cannot resolve."""
    encoded = json.dumps(call).encode()
    if form == "batch":
        return json.dumps([call, _call("capture.create", {})]).encode(), False
    if form == "invalid":
        return encoded + b",", False
    return encoded[: len(encoded) - 3], True  # "overflow": a prefix past the buffer


_UNRESOLVED_FORMS = ["batch", "invalid", "overflow"]


@pytest.mark.parametrize("facade", [False, True])
@pytest.mark.parametrize("form", _UNRESOLVED_FORMS)
def test_an_unresolved_request_naming_write_text_is_omitted(form: str, facade: bool) -> None:
    payload = {"workspace_id": "mcp", "path": "n.md", "text": _FILE_TEXT}
    call = (
        _files_call(
            WRITE_TOOL, {"capability": "files.write_text", "arguments": {"payload": payload}}
        )
        if facade
        else _files_call("files.write_text", {"payload": payload})
    )
    raw, overflowed = _unresolved_request(form, call)
    row = _row(_exchange(raw_request=raw, request_overflowed=overflowed))
    assert row["capability"] is None
    stored = _serialized(row)
    assert _FILE_TEXT not in stored
    assert OMITTED in stored


@pytest.mark.parametrize("facade", [False, True])
@pytest.mark.parametrize("form", _UNRESOLVED_FORMS)
def test_an_unresolved_request_naming_preview_omits_the_response_text(
    form: str, facade: bool
) -> None:
    payload = {"workspace_id": "mcp", "path": "n.md"}
    call = (
        _files_call(READ_TOOL, {"capability": "files.preview", "arguments": {"payload": payload}})
        if facade
        else _files_call("files.preview", {"payload": payload})
    )
    raw, overflowed = _unresolved_request(form, call)
    envelope = {"result": {"text": _FILE_TEXT, "binary": False, "next_offset": None}}
    response = [_files_result(envelope)] if form == "batch" else _files_result(envelope)
    row = _row(_exchange(response=response, raw_request=raw, request_overflowed=overflowed))
    assert row["capability"] is None
    assert _FILE_TEXT not in _serialized(row)


@pytest.mark.parametrize("form", _UNRESOLVED_FORMS)
def test_an_unresolved_request_naming_neither_keeps_its_text(form: str) -> None:
    raw, overflowed = _unresolved_request(
        form, _files_call("capture.create", {"payload": {"title": "an ordinary capture"}})
    )
    row = _row(
        _exchange(
            response=_tool_result("an ordinary reply", is_error=False),
            raw_request=raw,
            request_overflowed=overflowed,
        )
    )
    stored = _serialized(row)
    assert "an ordinary capture" in stored
    if form == "batch":
        assert "an ordinary reply" in stored
        assert OMITTED not in stored
    else:
        # Fail-closed: an unparsed or overflowed request cannot rule out a
        # `files.preview`, so the response `text` is omitted (the request has no
        # `text` key and is kept).
        assert "an ordinary reply" not in stored
        assert row["request_body_text"] != OMITTED


@pytest.mark.parametrize("form", ["invalid", "overflow"])
def test_an_unparsed_request_omits_any_response_text(form: str) -> None:
    """A `files.preview` whose name the capture cannot see still has its text omitted.

    The name lies past the buffer cut (overflow) or is `\\u`-escaped in a body that
    is not JSON (invalid), so nothing in the captured request names the
    capability; the response's `text` is omitted all the same.
    """
    call = _files_call("files.preview", {"payload": {"workspace_id": "mcp", "path": "n.md"}})
    encoded = json.dumps(call).encode().replace(b"files.preview", b"files.pr\\u0065view")
    raw, overflowed = (encoded + b",", False) if form == "invalid" else (encoded[:20], True)
    assert b"files.preview" not in raw
    envelope = {"result": {"text": _FILE_TEXT, "binary": False, "next_offset": None}}
    row = _row(
        _exchange(response=_files_result(envelope), raw_request=raw, request_overflowed=overflowed)
    )
    assert row["capability"] is None
    stored = _serialized(row)
    assert _FILE_TEXT not in stored
    assert OMITTED in stored


def test_an_unresolved_batch_naming_neither_keeps_a_text_value() -> None:
    raw, overflowed = _unresolved_request(
        "batch", _files_call("capture.create", {"payload": {"text": "an ordinary capture"}})
    )
    stored = _serialized(_row(_exchange(raw_request=raw, request_overflowed=overflowed)))
    assert "an ordinary capture" in stored
    assert OMITTED not in stored


#: Past the request limit (762,288 bytes): a client that keeps sending is cut
#: off there, and only that prefix reaches the row builder.
_REQUEST_LIMIT = 762_288


def _name_after_text(facade: bool, *, name: str = "files.write_text") -> bytes:
    """A `files.write_text` call whose name is serialised after a large `text`."""
    payload = {"workspace_id": "mcp", "path": "n.md", "text": _FILE_TEXT + "x" * 900_000}
    params: dict[str, object] = (
        {
            "arguments": {"arguments": {"payload": payload}, "capability": name},
            "name": WRITE_TOOL,
        }
        if facade
        else {"arguments": {"payload": payload}, "name": name}
    )
    call = {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": params}
    return json.dumps(call).encode()


@pytest.mark.parametrize("facade", [False, True])
def test_an_overflowed_prefix_cut_before_the_name_omits_the_text(facade: bool) -> None:
    raw = _name_after_text(facade)[:_REQUEST_LIMIT]
    assert b"files.write_text" not in raw
    row = _row(_exchange(raw_request=raw, request_overflowed=True))
    assert row["capability"] is None
    assert _FILE_TEXT not in _serialized(row)
    assert row["request_body_text"] == OMITTED


@pytest.mark.parametrize("facade", [False, True])
def test_an_invalid_body_with_an_escaped_name_after_the_text_omits_the_text(
    facade: bool,
) -> None:
    raw = _name_after_text(facade).replace(b"files.write_text", b"files.write\\u005ftext") + b","
    assert b"files.write_text" not in raw
    row = _row(_exchange(raw_request=raw))
    assert row["capability"] is None
    assert _FILE_TEXT not in _serialized(row)
    assert row["request_body_text"] == OMITTED


@pytest.mark.parametrize("form", ["invalid", "overflow"])
def test_an_unparsed_request_that_may_hold_a_text_key_is_omitted(form: str) -> None:
    """Fail-closed: an unparsed body is kept only if it can hold no `text` key."""
    for arguments in (
        {"payload": {"text": _FILE_TEXT}},
        {"payload": {"t\\u0065xt": _FILE_TEXT}},
    ):
        raw, overflowed = _unresolved_request(form, _files_call("capture.create", arguments))
        raw = raw.replace(b"\\\\u0065", b"\\u0065")
        row = _row(_exchange(raw_request=raw, request_overflowed=overflowed))
        assert _FILE_TEXT not in _serialized(row)
        assert row["request_body_text"] == OMITTED
    utf16 = json.dumps(_files_call("capture.create", {"payload": {"text": _FILE_TEXT}}))
    row = _row(_exchange(raw_request=utf16.encode("utf-16-le")[:-2], request_overflowed=True))
    assert row["request_body_text"] == OMITTED


def test_the_unparsed_body_check_is_cheap_and_total_on_odd_input() -> None:
    bodies = [
        b"[" * 200_000 + b"]" * 200_000 + b",",
        b"\xff\xfe" * 1024 + b"text",
        b"x" * (16 * 1024 * 1024),
    ]
    # About 2.5 s locally. The bound catches a superlinear scan of the 16 MiB
    # body, which would take far longer; 30 s leaves headroom for a loaded CI
    # xdist runner (10 s failed there at about 11 s, operator-approved change).
    for raw in bodies:
        started = time.perf_counter()
        row = _row(_exchange(raw_request=raw, request_overflowed=True))
        assert time.perf_counter() - started < 30
        assert row["capability"] is None


def test_the_notebook_pages_images_and_typed_text_are_omitted_from_the_stored_response() -> None:
    """WP-RMNT-1: page images, typed page text, headings and Meeting titles are never stored."""
    typed, title = "Field Notes - Synthetic Person 9911", "Synthetic standup 9922"
    image = "iVBORw0KGgoSyntheticPngData9933"
    request = _files_call(
        "notebooks.transcription.pages", {"payload": {"read_id": "nbrd_x", "version": 1}}
    )
    envelope = {
        "result": {
            "meeting_title": title,
            "notebook_name": title,
            "pages": [{"page": 2, "heading": typed, "typed_text": typed, "image": {}}],
        }
    }
    result = _files_result(envelope)
    result["result"]["content"].append({"type": "image", "data": image, "mimeType": "image/png"})
    row = _row(_exchange(request, result))
    assert row["capability"] == "notebooks.transcription.pages"
    stored = _serialized(row)
    for text in (typed, title, image):
        assert text not in stored
    assert OMITTED in stored


def test_the_notebook_submit_request_texts_are_omitted() -> None:
    """WP-RMNT-1: transcribed handwriting, people and unreadable notes are never stored."""
    line, person, note = "Synthetic line 4411", "Synthetic Person 4422", "Synthetic note 4433"
    request = _files_call(
        "notebooks.transcription.submit",
        {
            "payload": {
                "read_id": "nbrd_x",
                "version": 1,
                "ink_set_sha256": "a" * 64,
                "transcription": {
                    "pages": [{"page": 2, "person": person, "entries": [{"text": line}]}],
                    "unreadable": [{"page": 2, "note": note}],
                },
            }
        },
    )
    row = _row(_exchange(request, _files_result({"result": {"replayed": False}})))
    stored = _serialized(row)
    for text in (line, person, note):
        assert text not in stored
    assert OMITTED in stored

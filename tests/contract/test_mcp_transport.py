"""The MCP transport as a protocol, not as a function call.

`SPEC-AC-001`'s parity lives in `test_transport_parity.py`. What is here is the
part of the MCP adapter that has no counterpart in the other two transports and
that a parity matrix therefore cannot reach:

* the **handshake** — `initialize` answers, negotiates a protocol version, and
  declares a tools capability;
* the **tool list** — derived from the handler-backed capability set rather than
  maintained, so a declared name without a handler is not published, and the
  schema for an implemented capability is derived from the command it builds;
* **stdio, in a real child process** — the transport `D-26` and `D-30` actually
  authorise, driven once end to end by the SDK's own client over pipes, because
  every other test here uses in-memory streams and would pass on a build whose
  stdio path was broken;
* **malformed input** — a bad tool name, arguments that are not a document, a
  payload past the ceiling — each a typed error rather than a protocol failure,
  a crash, or a stack trace.

The async boundary is asserted rather than described: `tools/call` runs the
synchronous application off the event loop, and a test that could not tell would
pass on a build that blocked it.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any, Final

import apps.gateway as gateway
import pytest
from tests.communications_reads_samples import COMMUNICATIONS_READ_CAPABILITIES
from tests.communications_status_override_samples import (
    STATUS_OVERRIDE_CAPABILITIES,
)
from tests.conftest import (
    FakeProviders,
    Scene,
    World,
    build_service,
    operator,
    staged_record,
    staged_search,
)
from tests.contract.test_transport_parity import a_permitted_purpose, document, payloads_for
from tests.file_publication_samples import FILE_PUBLICATION_CAPABILITIES
from tests.files_workspace_samples import FILES_WORKSPACE_CAPABILITIES
from tests.meeting_context_samples import (
    MEETING_CONTEXT_CAPABILITIES,
)
from tests.project_reports_reads_samples import (
    PROJECT_REPORTS_READ_CAPABILITIES,
)
from tests.schedule_p6_samples import SCHEDULE_P6_CAPABILITIES
from tests.schedule_scenario_samples import SCHEDULE_SCENARIO_CAPABILITIES
from tests.transports import McpTransport, mcp_transport

import my_pa.adapters.mcp.server as mcp_module
from my_pa.adapters.mcp import TOOLS, create_mcp_server
from my_pa.adapters.mcp.tools import payload_schema_for
from my_pa.adapters.normalization import MAX_REQUEST_BYTES, PAYLOAD_KEY
from my_pa.application.commands import Command, ListTasks
from my_pa.application.service import _HANDLERS
from my_pa.contracts.v1.envelope import RequestMetadata
from my_pa.contracts.v1.errors import ErrorCode
from my_pa.domain.identity.operation import Capability
from my_pa.domain.program.vocabulary import PROGRAM_REPORTING_CAPABILITIES

MCP_SOURCE = Path(mcp_module.__file__).read_text(encoding="utf-8")

HANDLER_CAPABILITIES: Final = tuple(
    capability for capability in Capability if capability in _HANDLERS
)
HANDLER_UNWIRED_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    # `PC-CM-RUN01-WP07` wired `constraints.create_published`, which was the
    # last declared name without a handler, so this set is empty. It stays a
    # set, and the rules below stay written against it, because that is the
    # shape a future package needs to declare a name ahead of wiring it.
)


def _gateway_child_command(*arguments: str) -> list[str]:
    """Run the real composition root while isolating its database startup hook."""
    bootstrap = (
        "import apps.gateway as gateway; "
        "from my_pa.bootstrap.gateway import GatewayRuntime; "
        "GatewayRuntime.observe_reenrichment_versions = lambda self, **kwargs: (); "
        "raise SystemExit(gateway.main())"
    )
    return [sys.executable, "-c", bootstrap, *arguments]


#: What the `served` fixture hands a test: a session that has not been entered
#: yet, so a test that wants two of them can have two.
type Served = AbstractContextManager[McpTransport]


@pytest.fixture
def served(scene: Scene) -> Served[McpTransport]:
    """One running MCP server and an initialized client over it."""
    staged_record(scene, text="quarterly revenue review")
    scene.world.searches[scene.enrollment.enrollment_id] = staged_search(scene)
    # KLP-WP-03: the Knowledge plane composed too, so the listing below is the
    # whole local surface; nothing in this module calls a Knowledge handler.
    # Record lineage S1: the lineage plane too, for the same reason; S3: and its
    # backfill sub-switch.
    return mcp_transport(
        build_service(
            scene.world,
            scene.providers,
            knowledge_assertions_enabled=True,
            lineage_enabled=True,
            lineage_backfill_enabled=True,
            # Record lineage S4: and the Program-reporting sub-switch.
            program_reporting_enabled=True,
            # CPM Workbench S5b-2: and the Schedule switch.
            schedule_enabled=True,
        ),
        scene.principal,
    )


# ---- the handshake -----------------------------------------------------------


def test_initialize_answers_with_this_build(served: Served[McpTransport], scene: Scene) -> None:
    """`initialize` is the SDK's, and what it announces is this package's."""
    with served as session:
        result = session.initialize_result()
    assert result.server_info.name == mcp_module.SERVER_NAME
    assert result.server_info.version == "0.1.0"
    assert result.protocol_version, "no protocol version was negotiated"
    assert result.capabilities.tools is not None, "the server declares no tools capability"


def test_the_server_name_is_neutral() -> None:
    """`AGENTS.md` section 4: an MCP capability name carries no former-employer branding."""
    names = [mcp_module.SERVER_NAME, *(tool.name for tool in TOOLS)]
    for name in names:
        assert name == name.lower()
        assert not {"hb", "hbintel", "hedrick"} & set(name.replace(".", " ").split())


# ---- the tool list, derived --------------------------------------------------


def test_tools_list_publishes_exactly_the_local_capability_set(
    served: Served[McpTransport],
) -> None:
    """Over the protocol, local stdio withholds authenticated-client operations."""
    with served as session:
        listed = session.list_tools()
    assert [tool.name for tool in listed.tools] == [
        capability.value
        for capability in HANDLER_CAPABILITIES
        if capability not in _AUTHENTICATED_CLIENT_CAPABILITIES
        and capability not in _TRANSFER_UPLOADS
        and capability not in SCHEDULE_SCENARIO_CAPABILITIES
        and capability not in FILES_WORKSPACE_CAPABILITIES
        and capability not in FILE_PUBLICATION_CAPABILITIES
        and capability not in COMMUNICATIONS_READ_CAPABILITIES
        and capability not in SCHEDULE_P6_CAPABILITIES
        and capability not in PROJECT_REPORTS_READ_CAPABILITIES
        and capability not in MEETING_CONTEXT_CAPABILITIES
        and capability not in STATUS_OVERRIDE_CAPABILITIES
    ]
    # WP05b: the 4 custody names are listed over stdio as the attested confirms
    # are; the handler denies them there (no operator surface). WP06: the 4
    # transfer uploads need a content store and staging this world lacks;
    # `reports.transfer.read_chunk` is listed. Schedule Scenarios S6-3: the 26
    # plane names need the plane switch this world leaves off. Files workspace
    # WP5: the 17 `files.*` names need a workspace root this world lacks.
    # Communications intelligence WP3b-S4 adds the review and the reconcile.
    # WP1 +2, LMR-2 +1, SUS-2 +3, WP2/WP3 +4, WP4 +7, WP5/WP6 +6, RMNT-1 +3, ELR-2a +1,
    # PDI-3 +8, CITE +1, NIX-2 +2, EIX-2 +2
    assert len(listed.tools) == 295
    assert all(tool.description for tool in listed.tools), "a tool has no description"


def test_handler_unwired_capabilities_publish_no_mcp_tools() -> None:
    assert set(Capability) - set(_HANDLERS) == HANDLER_UNWIRED_CAPABILITIES
    assert {tool.name for tool in TOOLS} == {
        capability.value for capability in HANDLER_CAPABILITIES
    }
    assert len(TOOLS) == len(HANDLER_CAPABILITIES)
    assert not {capability.value for capability in HANDLER_UNWIRED_CAPABILITIES} & {
        tool.name for tool in TOOLS
    }


def test_no_capability_name_is_written_down_in_the_adapter() -> None:
    """The list is derived, and this is what makes "derived" checkable.

    The derived expectation above could also be satisfied by names typed out by
    hand that happen to match today. What rules that out is that none of the
    capability strings appears in the adapter's source at all: implemented
    handlers publish generically, while handler-unwired names stay absent.
    """
    adapters = Path(mcp_module.__file__).resolve().parent
    for path in sorted(adapters.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        named = sorted(c.value for c in Capability if f'"{c.value}"' in text)
        assert not named, f"{path.name} writes the capability names {named} down"


def test_a_ninth_capability_gets_a_schema_without_the_adapter_being_edited() -> None:
    """The derivation is generic, shown against a command that does not exist.

    A synthetic thirteenth command is put through the same schema builder the
    twelve go through. If the builder were a lookup table it would have nothing to say
    about this one; because it reads the dataclass, it describes it exactly.
    """
    from dataclasses import dataclass

    @dataclass(frozen=True)
    class NinthCommand:
        """`ninth.capability`: a command this build does not have."""

        subject_id: str
        tags: tuple[str, ...]
        limit: int | None = None
        verbose: bool = False

    schema = payload_schema_for(NinthCommand)
    assert schema["properties"] == {
        "subject_id": {"type": "string"},
        "tags": {"type": "array", "items": {"type": "string"}},
        "limit": {"type": "integer"},
        "verbose": {"type": "boolean"},
    }
    assert schema["required"] == ["subject_id", "tags"]


def test_list_tasks_publishes_an_exact_calendar_date_schema() -> None:
    work_date = payload_schema_for(ListTasks)["properties"]["work_date"]
    assert work_date == {
        "type": "string",
        "format": "date",
        "pattern": r"^\d{4}-\d{2}-\d{2}$",
    }


def test_every_report_kind_field_publishes_the_token_pattern_not_the_builtin_enum() -> None:
    """R2: a kind is a built-in or one the caller registered, so no enum can list it.

    Every command with an `artifact_kind` publishes the lower_snake token pattern,
    points the caller at `reports.types.list`, and never the five built-ins as
    a closed `enum` -- which would tell a model its own registered kinds are
    invalid.
    """
    with_kind = [
        command
        for command in Command.__value__.__args__
        if "artifact_kind" in payload_schema_for(command)["properties"]
    ]
    assert {command.capability for command in with_kind} == {
        Capability.REPORTS_COMMIT,
        Capability.REPORTS_RECORD_RUN_STATE,
        Capability.REPORTS_LATEST,
        Capability.REPORTS_LIST,
        Capability.REPORTS_SEARCH,
        Capability.REPORTS_TYPES_CREATE,
    }
    for command in with_kind:
        kind = payload_schema_for(command)["properties"]["artifact_kind"]
        assert kind["type"] == "string", command.__name__
        assert kind["pattern"] == "^[a-z][a-z0-9_]{0,63}$", command.__name__
        assert "enum" not in kind, command.__name__
        if command.capability is not Capability.REPORTS_TYPES_CREATE:
            assert "reports.types.list" in kind["description"], command.__name__


def test_every_command_field_has_a_described_json_type() -> None:
    """No published schema silently says "anything" about a field that has a type.

    The builder answers `{}` for a shape it does not describe, which is honest
    at run time and would be a slow erosion if it became normal. This is what
    keeps it from becoming normal.
    """
    for command in Command.__value__.__args__:
        schema = payload_schema_for(command)
        undescribed = sorted(name for name, value in schema["properties"].items() if not value)
        assert not undescribed, f"{command.__name__} publishes {undescribed} as unconstrained"


def test_a_tool_schema_is_the_document_normalize_reads() -> None:
    """The published schema and the accepted document are the same shape.

    A schema that advertised fields `normalize` rejects, or omitted ones it
    requires, would be a client's only description of a request being wrong.
    `capability` is the one deliberate removal: the tool name carries it, and a
    document that names it again is refused.
    """
    for capability, tool in zip(HANDLER_CAPABILITIES, TOOLS, strict=True):
        properties = set(tool.input_schema["properties"])
        assert "capability" not in properties
        assert properties == (set(RequestMetadata.model_fields) - {"capability"}) | {PAYLOAD_KEY}
        assert tool.input_schema["additionalProperties"] is False
        assert tool.name == capability.value


def test_a_pruned_definition_is_not_left_dangling() -> None:
    """Removing `capability` must remove its definition too, or the schema lies."""
    for tool in TOOLS:
        rendered = json.dumps(tool.input_schema)
        assert "Capability" not in rendered, "the removed field's definition survived"
        for name in tool.input_schema.get("$defs", {}):
            assert f'"#/$defs/{name}"' in rendered, f"{name} is defined and referenced by nothing"


def test_the_schema_builder_would_notice_an_undescribed_type() -> None:
    """Guard the rule above: a builder that described everything proves nothing."""
    from dataclasses import dataclass

    @dataclass(frozen=True)
    class Odd:
        """A field shape nothing here describes."""

        mapping: dict[str, int]

    assert payload_schema_for(Odd)["properties"] == {"mapping": {}}


def test_a_command_may_publish_nested_object_item_shape() -> None:
    """Unconstrained dict tuples can still publish the item contract they enforce."""
    from dataclasses import dataclass

    @dataclass(frozen=True)
    class Nested:
        items: tuple[dict[str, object], ...]

    Nested.mcp_payload_properties = {  # type: ignore[attr-defined]
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"kind": {"type": "string"}},
                "required": ["kind"],
            },
        }
    }
    items = payload_schema_for(Nested)["properties"]["items"]
    assert items["items"]["properties"]["kind"] == {"type": "string"}
    assert items["items"]["required"] == ["kind"]


def test_a_command_may_publish_payload_schema_applicators() -> None:
    """Variant discrimination lives on the payload object, not as invented fields."""
    from dataclasses import dataclass

    @dataclass(frozen=True)
    class Nested:
        schema_version: str
        items: tuple[dict[str, object], ...]

    Nested.mcp_payload_properties = {  # type: ignore[attr-defined]
        "items": {"type": "array", "items": {"type": "object"}},
        "if": {
            "properties": {"schema_version": {"const": "v1"}},
            "required": ["schema_version"],
        },
        "then": {"properties": {"items": {"maxItems": 1}}},
    }
    schema = payload_schema_for(Nested)
    assert schema["if"]["properties"]["schema_version"] == {"const": "v1"}
    assert schema["then"]["properties"]["items"]["maxItems"] == 1
    assert "if" not in schema["properties"]
    assert "then" not in schema["properties"]


# ---- tools/call --------------------------------------------------------------


def test_a_call_returns_the_envelope_bytes_and_not_a_reassembled_shape(
    served: Served[McpTransport],
    scene: Scene,
) -> None:
    """One content block, the envelope's own canonical JSON, `isError` from the answer."""
    with served as session:
        result = session.call(
            Capability.CAPABILITIES_GET.value,
            document(Capability.CAPABILITIES_GET, scene.principal.principal_id, {}),
        )
    assert result.is_error is False
    assert len(result.content) == 1
    assert result.content[0].type == "text"
    envelope = json.loads(result.content[0].text)
    assert envelope["error"] is None
    assert envelope["disclosure"] is not None


def test_a_refusal_sets_is_error(served: Served[McpTransport], scene: Scene) -> None:
    """The protocol's failure flag is a function of the envelope, not a second judgement."""
    with served as session:
        result = session.call(
            Capability.SOURCES_LIST.value,
            document(
                Capability.SOURCES_LIST,
                scene.principal.principal_id,
                {"source_id": "not-an-identifier"},
            ),
        )
    assert result.is_error is True
    body = json.loads(result.content[0].text)
    assert (body.get("error") or body)["code"] == ErrorCode.INVALID_REQUEST.value


#: Every way a tool call can arrive malformed, and what each is. Each is a typed
#: error rather than a protocol failure: the connection survives and the client
#: gets an answer it can read.
MALFORMED = [
    ("a tool that does not exist", "sources.destroy", {}),
    ("a tool name that is empty", "", {}),
    ("a tool name that is a capability prefix", "sources", {}),
    ("no arguments at all", Capability.SOURCES_LIST.value, None),
    ("arguments that are not a document", Capability.SOURCES_LIST.value, {"payload": []}),
    ("a payload field that does not exist", Capability.SOURCES_LIST.value, None),
]


@pytest.mark.parametrize(("name", "tool", "arguments"), MALFORMED, ids=lambda value: str(value))
def test_malformed_input_is_a_typed_error(
    name: str,
    tool: str,
    arguments: dict[str, Any] | None,
    served: Served[McpTransport],
    scene: Scene,
) -> None:
    """Never a stack trace, never an unhandled exception, always a code."""
    if name == "a payload field that does not exist":
        arguments = document(
            Capability.SOURCES_LIST,
            scene.principal.principal_id,
            {"source_id": scene.source.source_id, "not_a_field": 1},
        )
    with served as session:
        result = session.call(tool, arguments)
        # The connection is still usable, which is the half a single call
        # cannot show: a handler that took the server down would answer the
        # first request and none after it.
        after = session.call(
            Capability.CAPABILITIES_GET.value,
            document(Capability.CAPABILITIES_GET, scene.principal.principal_id, {}),
        )
    assert result.is_error is True, name
    body = json.loads(result.content[0].text)
    code = (body.get("error") or body)["code"]
    assert code == ErrorCode.INVALID_REQUEST.value, name
    assert "Traceback" not in result.content[0].text
    assert after.is_error is False, f"the connection did not survive {name}"


def test_a_payload_past_the_ceiling_is_refused(served: Served[McpTransport], scene: Scene) -> None:
    """The bound is the HTTP transport's own, so three transports enforce one number."""
    oversized = document(
        Capability.SOURCES_LIST,
        scene.principal.principal_id,
        {"source_id": scene.source.source_id, "filler": "x" * (MAX_REQUEST_BYTES + 1)},
    )
    with served as session:
        result = session.call(Capability.SOURCES_LIST.value, oversized)
    assert result.is_error is True
    body = json.loads(result.content[0].text)
    assert (body.get("error") or body)["code"] == ErrorCode.INVALID_REQUEST.value
    assert "x" * 64 not in result.content[0].text, "the oversized payload was echoed"


def test_the_ceiling_admits_the_largest_request_the_contract_allows(
    served: Served[McpTransport],
    scene: Scene,
) -> None:
    """Guard the bound: one set below a real request would refuse legitimate work."""
    enrollment = document(
        Capability.SOURCES_ENROLL,
        scene.principal.principal_id,
        payloads_for(scene, staged_record(scene, text="x"))[Capability.SOURCES_ENROLL],
    )
    assert len(json.dumps(enrollment).encode()) < MAX_REQUEST_BYTES
    with served as session:
        result = session.call(Capability.SOURCES_ENROLL.value, enrollment)
    assert result.is_error is False, result.content[0].text


# ---- the async boundary ------------------------------------------------------


def test_the_application_runs_off_the_event_loop(scene: Scene) -> None:
    """`D-27`: the synchronous application does not run on the loop thread.

    Measured rather than described. The service records the thread it was
    invoked on; a handler that called it directly would record the loop's own
    thread, and every other test in this file would still pass while one slow
    request stalled every other request on the connection.
    """
    threads: list[str] = []
    service = build_service(scene.world, scene.providers)
    invoke = service.invoke

    def watched(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 - a pass-through
        threads.append(threading.current_thread().name)
        return invoke(*args, **kwargs)

    object.__setattr__(service, "invoke", watched)
    with mcp_transport(service, scene.principal) as session:
        session.call(
            Capability.CAPABILITIES_GET.value,
            document(Capability.CAPABILITIES_GET, scene.principal.principal_id, {}),
        )
    assert threads, "the application was never invoked"
    assert threads[0] != "mcp-under-test", f"the application ran on the loop thread: {threads}"


# ---- stdio, in a real child process ------------------------------------------


def _framed(message: dict[str, Any]) -> bytes:
    return (json.dumps(message) + "\n").encode()


def _child_tool_list(**settings: str) -> tuple[list[str], bytes]:
    """Spawn `apps/gateway.py mcp`, handshake, `tools/list`, and return the names.

    Factored out because WP-28 gave the surface two composition-time switches,
    and the only honest way to test a switch that is read at startup is to start
    the process with it set. Everything about the child is the same in each
    case except the environment, so the differences below are the settings and
    nothing else. The separately tested database startup observer is replaced
    at its class boundary so this non-database process test can reach stdio.
    """
    environment = {
        **os.environ,
        "PYTHONPATH": (
            f"{Path(gateway.__file__).resolve().parents[1] / 'src'}:"
            f"{Path(gateway.__file__).resolve().parents[1]}"
        ),
        "MY_PA_DATABASE_URL": "postgresql+psycopg://someone@127.0.0.1:1/nothing",
        **settings,
    }
    process = subprocess.Popen(  # noqa: S603 - fixed argument list, no shell
        _gateway_child_command("mcp"),
        cwd=Path(gateway.__file__).resolve().parents[1],
        env=environment,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert process.stdin is not None and process.stdout is not None
        process.stdin.write(
            _framed(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "0"},
                    },
                }
            )
        )
        process.stdin.flush()
        first = process.stdout.readline()
        process.stdin.write(_framed({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        process.stdin.write(_framed({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}))
        process.stdin.flush()
        second = process.stdout.readline()
    finally:
        process.terminate()
        try:
            _, errors = process.communicate(timeout=30)
        except subprocess.TimeoutExpired:  # pragma: no cover - a failure path
            process.kill()
            _, errors = process.communicate(timeout=30)

    handshake = json.loads(first)
    assert handshake["id"] == 1, first
    assert handshake["result"]["serverInfo"]["name"] == mcp_module.SERVER_NAME
    listed = json.loads(second)
    assert listed["id"] == 2
    return [tool["name"] for tool in listed["result"]["tools"]], errors


#: The capabilities a process must be *composed* for, rather than merely
#: built with. Derived from the enum rather than written out, so another joins
#: without editing this file — and asserted non-empty below, because an empty set
#: would make both halves of the claim vacuous.
#:
#: Three families now. `documents.` needs a managed byte store. `entities.`
#: needs the relationship plane switched on, and that switch is the whole of
#: `D-RI-01`: `adapters.mcp.remote` derives the remote tool profile from the
#: capability set with no per-capability exclusion list, so "this build serves
#: it" and "a remote client can reach it" are one decision. This test is where
#: that decision is proved — against a real child process, in the transport an
#: operator actually runs, rather than against a code path.
#:
#: `relationship_memory.` joins them on its own switch, and needs the
#: `entities.` one as well: a memory's subject is an Entity whose ownership the
#: memory repository proves by reading the entity partition, so a build serving
#: memories without the plane that owns their subjects would be serving writes
#: it cannot validate. Two switches rather than one is what makes the family
#: withheld from the unconfigured child below.
_COMPOSED_PREFIXES: Final = ("documents.", "entities.", "relationship_memory.")

_COMPOSED_CAPABILITIES: Final = (
    frozenset(
        capability for capability in Capability if capability.value.startswith(_COMPOSED_PREFIXES)
    )
    | frozenset(
        # KLP-WP-03: the Knowledge Assertion plane, on its own default-off switch.
        # An explicit name set rather than a prefix: `knowledge.` is also the
        # always-composed extraction plane's prefix (KLP-AC-001).
        {
            Capability.KNOWLEDGE_ASSERTIONS_READ,
            Capability.KNOWLEDGE_ASSERTIONS_LIST,
            Capability.KNOWLEDGE_ASSERTIONS_SEARCH,
            Capability.KNOWLEDGE_ASSERTIONS_HISTORY,
            Capability.KNOWLEDGE_ASSERTIONS_REVEAL,
            Capability.KNOWLEDGE_ASSERTIONS_CREATE,
            # KLP-WP-05: provenance joins the plane's switch.
            Capability.RECORD_EVENTS_PROVENANCE,
        }
        # Record lineage S1: the lineage plane, on its own default-off switch.
    )
    | frozenset(
        capability
        for capability in Capability
        if capability.value.startswith(("issues.", "records.", "meetings.notes."))
        # WP-CITE: `records.cite` is not on the lineage plane; it is always served.
        and capability is not Capability.RECORDS_CITE
    )
    # Record lineage S4: the Program-reporting names, on their own default-off
    # sub-switch beside the lineage one.
    | frozenset(
        capability
        for capability in Capability
        if capability.value in PROGRAM_REPORTING_CAPABILITIES
    )
    # CPM Workbench S5b-2: the 7 Schedule names, on their own default-off switch.
    | frozenset(capability for capability in Capability if capability.value.startswith("schedule_"))
    # Reports Modernization WP06 T14: the 4 transfer uploads, composed only with
    # the report content store and the transfer staging (`MY_PA_REPORT_CONTENT_ROOT`).
    | frozenset(
        {
            Capability.REPORTS_TRANSFER_BEGIN,
            Capability.REPORTS_TRANSFER_APPEND,
            Capability.REPORTS_TRANSFER_FINALIZE,
            Capability.REPORTS_TRANSFER_ABORT,
        }
    )
    # Files workspace WP5: the 17 `files.*` names, composed only with the
    # workspace store (`MY_PA_FILES_WORKSPACE_ROOT`).
    | FILES_WORKSPACE_CAPABILITIES
    # BWFP WP6: the 6 publication names, composed only with their own switch.
    | FILE_PUBLICATION_CAPABILITIES
    # Communications intelligence WP4-S5: the 3 reads, composed only with
    # `MY_PA_COMMUNICATIONS_ENABLED`.
    | COMMUNICATIONS_READ_CAPABILITIES
    # P6 XER import S7-4a: the 7 P6 names, composed only with
    # `MY_PA_SCHEDULE_P6_ENABLED` over the Schedule switch.
    | SCHEDULE_P6_CAPABILITIES
    # Project-report reads WP4P-S4: the 5 reads, composed only with `MY_PA_PROJECT_REPORTS_ENABLED`.
    | PROJECT_REPORTS_READ_CAPABILITIES
    # Meeting context WP5-S5: the one read, composed only with `MY_PA_COMMUNICATIONS_ENABLED`.
    | MEETING_CONTEXT_CAPABILITIES
    | STATUS_OVERRIDE_CAPABILITIES
)

#: WP06 T14: the transfer uploads this module's in-memory world never composes.
_TRANSFER_UPLOADS: Final = frozenset(
    {
        Capability.REPORTS_TRANSFER_BEGIN,
        Capability.REPORTS_TRANSFER_APPEND,
        Capability.REPORTS_TRANSFER_FINALIZE,
        Capability.REPORTS_TRANSFER_ABORT,
    }
)

_AUTHENTICATED_CLIENT_CAPABILITIES: Final = frozenset(
    {
        Capability.GOODNOTES_PULL,
        Capability.GOODNOTES_COMPLETE,
        Capability.GOODNOTES_STATUS,
        # KLP-WP-04: the Knowledge discovery pair is served only to an
        # authenticated remote client (R6 section 6.1), on the pull precedent.
        Capability.KNOWLEDGE_ASSERTIONS_SUBMIT,
        Capability.KNOWLEDGE_DISCOVERY_CHECKPOINT,
    }
)

_UNCONFIGURED_LOCAL_CAPABILITIES: Final = (
    _COMPOSED_CAPABILITIES | _AUTHENTICATED_CLIENT_CAPABILITIES
)


def test_a_real_child_process_publishes_only_what_it_was_composed_with() -> None:
    """What `tools/list` publishes is what the process can serve, in a real child.

    **Two children, and the difference between them is one environment
    variable.**

    * *Unconfigured* — no `MY_PA_MANAGED_DOCUMENT_ROOT` and neither relationship
      switch, so no byte store is composed and the `documents.`, `entities.` and
      `relationship_memory.` names are all withheld. This is the state every
      process this build has run in; what WP-28 changed is that capabilities now
      exist which a process can lack the composition for, so "the tool list is
      the capability set" stopped being true and "the tool list is what this
      process can serve" took its place.
    * *Kill switch engaged* — nothing at all, in the transport an operator
      actually runs rather than in an in-memory session. A switch proved only
      against a memory stream would be a switch proved about a code path rather
      than about a process.

    Both children keep the unreachable database URL this module uses
    deliberately: neither composition reads a row. The *third* case — a process
    with a managed root, publishing every locally available capability — does
    read one, because the store is constructed with the configured source roots
    to refuse an overlapping root, so it is proved in
    `test_a_child_with_a_managed_root_publishes_every_locally_available_capability`
    against a real server instead.
    """
    assert _COMPOSED_CAPABILITIES, "no capability needs composition, so this proves nothing"

    unconfigured, _errors = _child_tool_list()
    assert unconfigured == [
        capability.value
        for capability in HANDLER_CAPABILITIES
        if capability not in _UNCONFIGURED_LOCAL_CAPABILITIES
    ]
    assert not any(name.startswith("documents.") for name in unconfigured)

    killed, _errors = _child_tool_list(MY_PA_MCP_SURFACE_DISABLED="true")
    assert killed == [], "the kill switch left tools published in a real child process"


@pytest.mark.database
def test_a_child_with_a_managed_root_publishes_every_locally_available_capability(
    tmp_path: Path, cloned_database_url: str
) -> None:
    """The other half: a fully composed local child publishes its local surface.

    Marked `database` because composing the byte store reads the configured
    source roots — the check that refuses a managed root which is, contains, or
    lies inside one — so a process with a managed root and no database refuses to
    start rather than composing a store that compared against nothing. That is
    the fail-closed direction and it is the reason this case cannot join the two
    above.

    The managed root is a `tmp_path` directory removed with the test. Nothing is
    written into it: no request is made, only a handshake and a listing.
    """
    root = tmp_path / "managed"
    root.mkdir()
    report_content = tmp_path / "report-content"
    report_content.mkdir()
    workspace = tmp_path / "files-workspace"
    workspace.mkdir()
    composed, _errors = _child_tool_list(
        MY_PA_DATABASE_URL=cloned_database_url,
        MY_PA_MANAGED_DOCUMENT_ROOT=str(root),
        MY_PA_RELATIONSHIP_INTELLIGENCE_ENABLED="true",
        # Every relationship switch, because each narrows the local surface. The
        # write switch withholds
        # the thirty-eight `entities.` writes on its own, the memory plane needs
        # the entity plane under it, and the identity-correction switch is a
        # third narrowing *inside* the write half that withholds the governed
        # merge's two halves; narrowing the claim to what a partly composed build
        # publishes would leave those names proved reachable in no composed
        # process at all. Phase B added the fourth switch and this list is the
        # thing that has to grow with it -- it did not, and a `database`-marked
        # test is invisible to the FAST tier, so the miss survived every fast
        # gate and was caught only by the full tier.
        MY_PA_RELATIONSHIP_INTELLIGENCE_WRITES_ENABLED="true",
        MY_PA_RELATIONSHIP_MEMORY_ENABLED="true",
        MY_PA_RELATIONSHIP_IDENTITY_CORRECTION_ENABLED="true",
        # The pull plane is independently disabled by default and requires a
        # bounded signing key when this composition test enables it. Local stdio
        # has no authenticated client identity, so publication still withholds
        # the three client-only operations below.
        MY_PA_GOODNOTES_PULL_ENABLED="true",
        MY_PA_GOODNOTES_PULL_CURSOR_SIGNING_KEY="synthetic-test-signing-key-00001",
        # KLP-WP-03: the Knowledge Assertion plane, which requires the entity
        # plane above and withholds its names unless on.
        MY_PA_KNOWLEDGE_ASSERTIONS_ENABLED="true",
        # Record lineage S1: the lineage plane's own switch, no dependency.
        MY_PA_LINEAGE_ENABLED="true",
        # Record lineage S3: the backfill sub-switch, which needs the one above.
        MY_PA_LINEAGE_BACKFILL_ENABLED="true",
        # Record lineage S4: the Program-reporting sub-switch, which needs lineage.
        MY_PA_PROGRAM_REPORTING_ENABLED="true",
        # CPM Workbench S5b-2: the Schedule switch, no dependency.
        MY_PA_SCHEDULE_ENABLED="true",
        # Schedule Scenarios S6-3 (contract section 15.8): the plane switch.
        MY_PA_SCHEDULE_SCENARIOS_ENABLED="true",
        # Communications intelligence WP4-S5: the read switch, no dependency.
        MY_PA_COMMUNICATIONS_ENABLED="true",
        # P6 XER import S7-4a (contract section 10.2): the P6 switch, which
        # stacks on the Schedule switch above.
        MY_PA_SCHEDULE_P6_ENABLED="true",
        # Project-report reads WP4P-S4: the read switch, no dependency.
        MY_PA_PROJECT_REPORTS_ENABLED="true",
        # Reports Modernization WP06 T14: the report content root, which composes
        # the content store and the transfer staging the 4 uploads need.
        MY_PA_REPORT_CONTENT_ROOT=str(report_content),
        # Files workspace WP5: the workspace root, which composes the store the
        # 17 `files.*` names need. A synthetic `tmp_path` directory, never read.
        MY_PA_FILES_WORKSPACE_ROOT=str(workspace),
        # BWFP WP6: the publication switch, which needs that root.
        MY_PA_FILES_PUBLICATION_ENABLED="true",
    )
    expected = [
        capability.value
        for capability in HANDLER_CAPABILITIES
        if capability not in _AUTHENTICATED_CLIENT_CAPABILITIES
    ]
    # Derived rather than spelled. A literal stood here saying 165 and stayed
    # there while three handlers were wired, because a `database`-marked case is
    # invisible to the FAST tier and nothing recomputed the figure. The
    # magnitude itself is still pinned, by
    # `test_tools_list_publishes_exactly_the_local_capability_set` above, which
    # FAST does run against the same derived list — so spelling it a second time
    # here bought a staleness risk and no tripwire.
    #
    # What is bound instead is the arithmetic that makes the withholding total:
    # every name in the withheld set must be one the handler set actually
    # publishes, so that subtracting the set's size is the same as filtering by
    # it. Planted and measured rather than assumed — adding a handler-unwired
    # name to the frozenset above gives 169 on the left and 168 on the right and
    # this line fails. It is deliberately *not* the whole claim: that the
    # withheld names are absent and the composed ones present is the business of
    # the three assertions below, and that the surface is the right size at all
    # is the FAST case's.
    assert len(expected) == len(HANDLER_CAPABILITIES) - len(_AUTHENTICATED_CLIENT_CAPABILITIES)
    assert composed == expected
    assert {capability.value for capability in _COMPOSED_CAPABILITIES} <= set(composed)
    assert not {capability.value for capability in _AUTHENTICATED_CLIENT_CAPABILITIES} & set(
        composed
    )
    assert not any(root.iterdir()), "a listing wrote into the managed root"


def test_the_stdio_transport_serves_a_real_child_process() -> None:
    """`D-26` and `D-30`: the transport an operator actually runs, over pipes.

    The composition root is started as a child, spoken to in JSON-RPC on its
    standard input, and read back from its standard output. Two things this
    proves that no in-memory session can: the stdio framing works in a process
    that owns real file descriptors, and **the startup notice is not on the
    wire** — a single line printed to standard output would be a parse failure
    on the client's first read, and the whole reason `_mcp` prints to standard
    error.

    It spawns an interpreter and is measured at under half a second, and it is
    deliberately **not** marked `slow`: the only CI selections are FAST and the
    database tier, so a `slow` mark on the one test that exercises the
    authorised transport would mean the authorised transport is never exercised
    in CI at all. The database URL is deliberately unreachable — composition is
    lazy and the handshake needs no connection, so nothing here depends on a
    server, and a URL that resolved would make this test depend on one. The
    separately tested startup observer is replaced at its class boundary in the
    child; everything from composition through stdio remains real.
    """
    environment = {
        **os.environ,
        "PYTHONPATH": (
            f"{Path(gateway.__file__).resolve().parents[1] / 'src'}:"
            f"{Path(gateway.__file__).resolve().parents[1]}"
        ),
        "MY_PA_DATABASE_URL": "postgresql+psycopg://someone@127.0.0.1:1/nothing",
    }
    process = subprocess.Popen(  # noqa: S603 - fixed argument list, no shell
        _gateway_child_command("mcp"),
        cwd=Path(gateway.__file__).resolve().parents[1],
        env=environment,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert process.stdin is not None and process.stdout is not None
        process.stdin.write(
            _framed(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "0"},
                    },
                }
            )
        )
        process.stdin.flush()
        first = process.stdout.readline()
        process.stdin.write(_framed({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        process.stdin.write(_framed({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}))
        process.stdin.flush()
        second = process.stdout.readline()
    finally:
        process.terminate()
        try:
            _, errors = process.communicate(timeout=30)
        except subprocess.TimeoutExpired:  # pragma: no cover - a failure path
            process.kill()
            _, errors = process.communicate(timeout=30)

    handshake = json.loads(first)
    assert handshake["id"] == 1, first
    assert handshake["result"]["serverInfo"]["name"] == mcp_module.SERVER_NAME
    listed = json.loads(second)
    assert listed["id"] == 2
    # *What* the list contains is the composition claim above, because it depends
    # on how the child was composed. What matters here is that a list came back
    # at all over real pipes: the framing worked and the stream was not
    # corrupted.
    assert listed["result"]["tools"], "the child published no tool at all"
    # And the operator's notice was on standard error, where it cannot corrupt
    # the stream the client is parsing.
    assert b"serving     mcp on stdio" in errors
    # Pinned to the whole sentence, not a fragment of it. The notice is printed
    # unconditionally and reads no store, so the only thing keeping it true is
    # that it states a condition instead of asserting an absence; a substring
    # match would have passed against the superseded wording, which asserted
    # that no source provider was configured at all.
    assert (
        b"notice      sources.list, sources.metadata and sources.fetch answer 'unavailable' "
        b"for every source no operator has registered; registration names the source's root "
        b"by exact path, and this process configures none"
    ) in errors


def test_the_composition_root_offers_no_network_option() -> None:
    """`D-30`: there is no host, no port, and no credential on the MCP path."""
    parser = gateway.build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["mcp", "--host", "0.0.0.0"])  # noqa: S104 - the value being refused
    parsed = parser.parse_args(["mcp"])
    assert parsed.command == "mcp"
    assert not hasattr(parsed, "port")


def test_the_server_is_composed_with_the_principal_it_is_given() -> None:
    """The transport chooses no principal; it is handed one, like the other two."""
    server = create_mcp_server(build_service(World(), FakeProviders({})), principal=operator())
    assert server.name == mcp_module.SERVER_NAME
    assert server.get_request_handler("tools/call") is not None
    assert server.get_request_handler("tools/list") is not None
    # And the surfaces `D-30` refuses are not registered.
    assert server.get_request_handler("resources/list") is None
    assert server.get_request_handler("prompts/list") is None


def test_a_permitted_purpose_exists_for_every_capability() -> None:
    """Guard the fixtures above: a capability with no permitted purpose is untestable."""
    assert {a_permitted_purpose(c) for c in Capability}


def test_reports_publish_and_the_extended_read_publish_their_exact_schemas() -> None:
    """Reports Modernization WP02: the canonical catalog entries, read off `TOOLS`.

    `reports.publish` is a write that is neither read-only nor destructive, and
    its payload names only caller fields: nothing the server derives. The one
    `reports.read` tool takes both identifier planes.
    """
    tools = {tool.name: tool for tool in TOOLS}
    publish = tools[Capability.REPORTS_PUBLISH.value]
    assert publish.annotations is not None
    assert publish.annotations.read_only_hint is False
    assert publish.annotations.destructive_hint is False
    payload = publish.input_schema["properties"]["payload"]
    assert payload["required"] == ["title", "content", "idempotency_key"]
    assert payload["additionalProperties"] is False
    assert set(payload["properties"]) == {
        "title",
        "content",
        "idempotency_key",
        "type",
        "topics",
        "tags",
        "summary",
        "report_date",
        "coverage_period",
        "associations",
        "metadata",
        "client_intent_id",
    }
    content = payload["properties"]["content"]
    # WP06 T10: exactly one of the closed inline object and the closed transfer
    # reference `{transfer: {session_id, content_token}}`.
    inline, reference = content["oneOf"]
    assert inline["properties"]["format"]["enum"] == ["markdown", "text", "json", "mixed"]
    assert inline["properties"]["encoding"]["enum"] == ["identity", "gzip+base64"]
    assert inline["additionalProperties"] is False
    assert reference["required"] == ["transfer"]
    assert reference["additionalProperties"] is False
    assert reference["properties"]["transfer"]["additionalProperties"] is False
    read = tools[Capability.REPORTS_READ.value]
    assert read.annotations is not None
    assert read.annotations.read_only_hint is True
    read_payload = read.input_schema["properties"]["payload"]
    assert read_payload["required"] == ["report_id"]
    assert read_payload["properties"]["report_id"]["pattern"] == "^(rpt|grpt)_[A-Za-z0-9]{8,64}$"
    assert set(read_payload["properties"]) == {
        "report_id",
        "include_body",
        "version_id",
        "version_number",
        "include_manifest",
        "include_withdrawn",
    }

"""The WP1 contract of native file publications: schemas, tables and golden vectors.

Schema and fixture conformance only. No server implements these operations: the
tests at the end hold that they are registered, composed and served nowhere.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import subprocess
from functools import cache
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from mcp.server.streamable_http_manager import RequestBodyLimitMiddleware
from mcp.types import JSONRPCRequest
from tests.conftest import DEFAULT_LIMITS
from tests.contract.files_publication.build_contract import render
from tests.contract.files_publication.model import Model

from my_pa.adapters.http.files_transfer import build_file_transfer_routes
from my_pa.adapters.mcp.server import _document
from my_pa.adapters.mcp.tools import TOOLS
from my_pa.adapters.normalization import _BUILDERS, MAX_REQUEST_BYTES
from my_pa.application.errors import InvalidRequestError, SafeDetail
from my_pa.application.file_publication_operations import FILE_PUBLICATION_CAPABILITIES
from my_pa.application.service import _HANDLERS, ApplicationService
from my_pa.contracts.ports import UnitOfWork
from my_pa.contracts.v1.errors import ErrorCode
from my_pa.domain.files import publication as contract
from my_pa.domain.files.publication import PublicationRefusal, decide_request_key, parse_inventory
from my_pa.domain.files.vocabulary import FilesReason
from my_pa.domain.identity.operation import Capability
from my_pa.domain.identity.purpose import Purpose

HERE = Path(__file__).parent / "files_publication"
VECTORS: dict[str, Any] = json.loads((HERE / "vectors.json").read_text(encoding="utf-8"))
TABLES: dict[str, Any] = json.loads((HERE / "contract.json").read_text(encoding="utf-8"))
SCHEMAS: dict[str, Any] = json.loads((HERE / "schemas.json").read_text(encoding="utf-8"))
NODE = shutil.which("node")


def cases(group: str) -> list[Any]:
    return [pytest.param(vector, id=vector["id"]) for vector in VECTORS[group]]


def validator(name: str) -> Draft202012Validator:
    return Draft202012Validator({**SCHEMAS, "$ref": f"#/$defs/{name}"})


def expand(spec: dict[str, Any]) -> list[dict[str, Any]]:
    """The compact large cases, as `client.ts` expands them."""
    nested = "/f" if spec.get("nested") else ""
    return [
        {
            "item_id": f"i{at:04d}",
            "relative_path": f"{spec['prefix']}{at:04d}{nested}"
            + "p" * (spec["last_pad"] if at == spec["count"] - 1 else spec["pad"]),
            "byte_length": spec["byte_length"],
            "sha256": "a" * 64,
            "intent": "create",
        }
        for at in range(spec["count"])
    ]


def request_of(vector: dict[str, Any]) -> Any:  # noqa: ANN401
    if "request_text" in vector:
        return json.loads(vector["request_text"])
    if "expand" in vector:
        return {**vector["request"], "entries": expand(vector["expand"])}
    return vector["request"]


def python_answer(vector: dict[str, Any]) -> dict[str, Any]:
    try:
        inventory = parse_inventory(request_of(vector))
    except PublicationRefusal as refusal:
        return {"error": {"field": refusal.field, "code": refusal.code, "index": refusal.index}}
    return {
        "files": inventory.files,
        "parents": len(inventory.parents),
        "total_bytes": inventory.total_bytes,
        "manifest_sha256": inventory.manifest_sha256,
        "canonical_bytes": len(inventory.canonical),
    }


# ---- the package itself ----------------------------------------------------------


def test_the_json_tables_are_what_their_builder_writes() -> None:
    for name, text in render().items():
        assert (HERE / name).read_text(encoding="utf-8") == text, name


def test_every_vector_is_named_once_and_maps_to_the_wp1_criteria() -> None:
    vectors = [
        vector
        for group in ("inventory", "request_keys", "settlement", "transitions", "wire")
        for vector in VECTORS[group]
    ]
    ids = [vector["id"] for vector in vectors]
    assert len(ids) == len(set(ids))
    wp1 = {"AC-01", "AC-02", "AC-03", "AC-11", "AC-12"}
    assert all(vector["ac"] and set(vector["ac"]) <= wp1 for vector in vectors)
    assert {ac for vector in vectors for ac in vector["ac"]} == wp1


def test_every_accepted_inventory_carries_a_foreign_digest() -> None:
    for vector in VECTORS["inventory"]:
        if "error" not in vector["expect"]:
            assert len(vector["expect"]["manifest_sha256"]) == 64, vector["id"]


# ---- the canonical inventory ----------------------------------------------------------


@pytest.mark.parametrize("vector", cases("inventory"))
def test_inventory_vector_in_python(vector: dict[str, Any]) -> None:
    assert python_answer(vector) == vector["expect"]
    if "canonical" in vector:
        # Hand-written bytes, so neither implementation vouches for itself.
        assert parse_inventory(vector["request"]).canonical == vector["canonical"].encode()
        assert (
            hashlib.sha256(vector["canonical"].encode()).hexdigest()
            == vector["expect"]["manifest_sha256"]
        )
    if "order" in vector:
        written = json.loads(parse_inventory(vector["request"]).canonical)
        assert [entry["item_id"] for entry in written["entries"]] == vector["order"]


@pytest.mark.parametrize("vector", cases("inventory"))
def test_inventory_vector_against_the_request_schema(vector: dict[str, Any]) -> None:
    """The schema refuses every shape fault; the cross-entry and path rules are code."""
    valid = validator("begin.request").is_valid(request_of(vector))
    assert valid is (vector["schema"] == "valid")


def test_equivalent_inventories_share_a_digest_and_others_do_not() -> None:
    digests = {
        vector["id"]: vector["expect"].get("manifest_sha256") for vector in VECTORS["inventory"]
    }
    shared = {digests[v["id"]] for v in VECTORS["inventory"] if v.get("same_as") == "order"}
    assert len(shared) == 1
    changed = [v for v in VECTORS["inventory"] if "differs_from" in v]
    assert len(changed) == 5
    for vector in changed:
        against = vector["differs_from"]
        reference = next(iter(shared)) if against == "order" else digests[against]
        assert digests[vector["id"]] != reference, vector["id"]


@cache
def typescript() -> dict[str, Any]:
    if NODE is None:
        pytest.skip("node is not installed")
    ran = subprocess.run(  # noqa: S603 - a fixed command over this package's own files
        [
            NODE,
            "--experimental-strip-types",
            "--no-warnings",
            str(HERE / "client.ts"),
            str(HERE / "vectors.json"),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if "bad option" in ran.stderr:
        pytest.skip("this node cannot run TypeScript")
    assert ran.returncode == 0, ran.stderr
    answers: dict[str, Any] = json.loads(ran.stdout)
    return answers


@pytest.mark.parametrize("vector", cases("inventory"))
def test_inventory_vector_in_typescript(vector: dict[str, Any]) -> None:
    if "python_only" in vector:
        assert vector["id"] not in typescript()
        return
    answer = typescript()[vector["id"]]
    if "error" in vector["expect"]:
        assert answer == {"error": vector["expect"]["error"]}
        return
    found = answer["ok"]
    assert found.pop("canonical").encode() == parse_inventory(request_of(vector)).canonical
    assert found == vector["expect"]


@pytest.mark.parametrize("vector", cases("request_keys"))
def test_request_key_vector(vector: dict[str, Any]) -> None:
    given = vector["input"]
    assert (
        decide_request_key(
            given["key"],
            given["manifest"],
            now=given["now"],
            retained_manifest_sha256=given["retained"],
            settled_at=given["settled_at"],
        ).value
        == vector["expect"]
    )
    assert typescript()[vector["id"]] == vector["expect"]


@pytest.mark.parametrize("vector", cases("settlement"))
def test_settlement_vector(vector: dict[str, Any]) -> None:
    given = vector["input"]
    items = [(state, reason) for state, reason in given["items"]]
    found = contract.settle(items, given["parents"], fence=given["fence"])
    assert {"state": found.state, "terminal": found.terminal} == vector["expect"]
    assert sum(found.item_counts.values()) == len(items)
    assert sum(found.parent_counts.values()) == len(given["parents"])
    assert typescript()[vector["id"]] == vector["expect"]


@pytest.mark.parametrize("vector", cases("transitions"))
def test_transition_vector(vector: dict[str, Any]) -> None:
    """Every step names what it expects; an expected `None` means the member is absent."""
    model = Model()
    allowed = TABLES["transitions"]
    for number, step in enumerate(vector["steps"]):
        before = model.records[model.current].state if model.records else None
        answer = model.step(step["op"], step["args"], VECTORS["t0"] + step["at"])
        expected = dict(step["expect"])
        for position, wanted in enumerate(expected.pop("results", [])):
            found = answer["results"][position]
            assert {name: found.get(name) for name in wanted} == wanted, (number, position)
        assert {name: answer.get(name) for name in expected} == expected, number
        after = model.publication.state
        if step["op"] != "begin" and before is not None and before != after:
            assert after in allowed[before], (number, before, after)
        for result in answer.get("results", []):
            assert result["disposition"] in set(
                SCHEMAS["$defs"]["stage.result"]["properties"]["disposition"]["enum"]
            )
            assert ("token" in result) is (result["disposition"] == "ISSUED")


@pytest.mark.parametrize("way", ["cancel", "expiry"])
def test_an_early_end_leaves_no_parent_waiting_in_the_model(way: str) -> None:
    """No vector has parents here, so the model said nothing about them (WP2 R02, C02)."""
    model, at = Model(), VECTORS["t0"]
    key = f"fpk1_{at}_{0:032x}"
    begun = {"key": key, "manifest": "m", "items": ["a"], "parents": ["d", "d/e"]}
    model.step("begin", begun, at)
    if way == "cancel":
        model.step("cancel", {}, at + 1)
    else:
        model.step("cancel", {}, at + 24 * 3600 + 1)
    assert model.publication.state == {"cancel": "CANCELLED", "expiry": "EXPIRED"}[way]
    assert model.publication.parents == {"d": "cancelled", "d/e": "cancelled"}


STAGING = {"begin", "stage", "write", "complete"}


@pytest.mark.parametrize(
    "vector",
    [
        case
        for case in cases("transitions")
        if {s["op"] for s in case.values[0]["steps"]} <= STAGING
    ],
)
def test_staging_trace_in_typescript(vector: dict[str, Any]) -> None:
    """The second implementation of the issuance ledger, step by step and whole answers.

    C01 passed every vector while only the Python model ran them.
    """
    model = Model()
    answers = typescript()[vector["id"]]
    assert len(answers) == len(vector["steps"])
    for number, (step, theirs) in enumerate(zip(vector["steps"], answers, strict=True)):
        ours = model.step(step["op"], step["args"], VECTORS["t0"] + step["at"])
        assert theirs == ours, number


def test_a_refusal_must_be_definitive() -> None:
    """`refused` never stands for an effect that could not be proven either way."""
    for reason in (None, "INSTALLED_VERSION_UNVERIFIED", "UNVERIFIED", "INDETERMINATE"):
        with pytest.raises(ValueError, match="definitive"):
            contract.settle([("refused", reason)], [])


@pytest.mark.parametrize("vector", cases("wire"))
def test_wire_vector(vector: dict[str, Any]) -> None:
    errors = list(validator(vector["schema"]).iter_errors(vector["payload"]))
    assert (not errors) is vector["valid"], errors


# ---- bounds and vocabulary ------------------------------------------------------------


def begin_of(count: int, path_bytes: int, last: int = 0, char: str = "é") -> dict[str, Any]:
    """`count` creates with paths of `path_bytes`, nearly all of it two-byte characters."""

    width = len(char.encode())

    def path(at: int, size: int) -> str:
        parts, left = [], size - 4
        while (taken := min(254, left) // width) > 0:
            parts.append(char * taken)
            left -= taken * width
            if left <= width:
                break
            left -= 1  # the separator
        found = f"{'/'.join(parts)}/{at:03d}{'x' * left}"
        assert len(found.encode()) == size
        return found

    return {
        "workspace_id": "mcp",
        "destination_root": "",
        "schema_version": 1,
        "request_key": f"fpk1_1798000000_{'0' * 32}",
        "entries": [
            {
                "item_id": f"i{at}",
                "relative_path": path(at, path_bytes + (last if at == count - 1 else 0)),
                "byte_length": 1,
                "sha256": "a" * 64,
                "intent": "create",
            }
            for at in range(count)
        ],
    }


def canonical_size(found: dict[str, Any]) -> int:
    kept = {name: value for name, value in found.items() if name != "request_key"}
    return len(contract.canonical_bytes(kept))


def frames(name: str, payload: dict[str, Any]) -> dict[str, bytes]:
    """The whole HTTP body, direct and through the facade, by each serializer in use."""
    direct = {"name": name, "arguments": {"payload": payload}}
    facade = {
        "name": "my_pa_write",
        "arguments": {"capability": name, "arguments": {"payload": payload}},
    }
    found: dict[str, bytes] = {}
    for route, params in (("direct", direct), ("facade", facade)):
        message = {"jsonrpc": "2.0", "id": 2**53 - 1, "method": "tools/call", "params": params}
        found[f"{route}, ASCII, default separators"] = json.dumps(message).encode()
        found[f"{route}, ASCII, compact"] = json.dumps(message, separators=(",", ":")).encode()
        sdk = JSONRPCRequest.model_validate(message)
        found[f"{route}, the MCP SDK"] = sdk.model_dump_json(by_alias=True).encode()
    return found


def transport_admits(body: bytes, *, declared: bool = True) -> bool:
    """Whether the SDK middleware that `mcp/remote.py` configures passes this body on."""
    received: list[bytes] = []
    statuses: list[int] = []

    async def app(_scope: Any, receive: Any, _send: Any) -> None:  # noqa: ANN401
        more = True
        while more:
            message = await receive()
            received.append(message.get("body", b""))
            more = message.get("more_body", False)

    chunks = [body[at : at + 65536] for at in range(0, len(body), 65536)]
    parts = iter(chunks)
    left = len(chunks)

    async def receive() -> dict[str, Any]:
        nonlocal left
        left -= 1
        return {"type": "http.request", "body": next(parts), "more_body": left > 0}

    async def send(message: Any) -> None:  # noqa: ANN401
        if message["type"] == "http.response.start":
            statuses.append(message["status"])

    headers = [(b"content-length", str(len(body)).encode())] if declared else []
    scope = {"type": "http", "method": "POST", "path": "/mcp", "headers": headers}
    asyncio.run(RequestBodyLimitMiddleware(app, MAX_REQUEST_BYTES)(scope, receive, send))
    admitted = b"".join(received) == body
    assert admitted or statuses == [413]
    return admitted


def admitted_by_the_application(payload: dict[str, Any]) -> bool:
    try:
        _document({"payload": payload})
    except InvalidRequestError:
        return False
    return True


@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_the_manifest_bound_and_the_transport_cap_at_their_edges(offset: int) -> None:
    """At one byte under, on and over 258,048, with the largest escape per byte."""
    count = 63
    size = (contract.MAX_MANIFEST_BYTES - canonical_size(begin_of(count, 40))) // count + 40
    found = begin_of(count, size)
    left = contract.MAX_MANIFEST_BYTES + offset - canonical_size(found)
    found = begin_of(count, size, left)
    assert canonical_size(found) == contract.MAX_MANIFEST_BYTES + offset
    if offset > 0:
        with pytest.raises(PublicationRefusal, match="manifest_too_large"):
            parse_inventory(found)
    else:
        assert len(parse_inventory(found).canonical) == contract.MAX_MANIFEST_BYTES + offset
    # Either way the transport delivers it, so the refusal is the named one.
    for name, body in frames("files.publication.begin", found).items():
        assert transport_admits(body), (name, len(body))
    assert admitted_by_the_application(found)


@pytest.mark.parametrize("declared", [True, False], ids=["content-length", "chunked"])
@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_the_encoded_request_cap_is_its_own_limit(offset: int, declared: bool) -> None:
    """Exact bytes, reached with insignificant whitespace around a valid small manifest."""
    message = frames("files.publication.begin", begin_of(1, 40))["direct, ASCII, compact"]
    body = message[:-1] + b" " * (MAX_REQUEST_BYTES + offset - len(message)) + b"}"
    assert len(body) == MAX_REQUEST_BYTES + offset
    assert transport_admits(body, declared=declared) is (offset <= 0)
    parse_inventory(json.loads(body)["params"]["arguments"]["payload"])  # valid either way


@pytest.mark.parametrize(
    "char", ["é", "日", "😀", '"', "x"], ids=["2B", "3B", "4B", "quote", "ascii"]
)
def test_escape_heavy_manifests_fit_every_real_frame(char: str) -> None:
    largest = 0
    for count in (61, 64, 96, 256):
        size = (contract.MAX_MANIFEST_BYTES - canonical_size(begin_of(count, 40))) // count + 40
        if char == '"':
            size //= 2  # canonical JSON escapes it already
        found = begin_of(count, min(size, 4090), char=char)
        assert len(parse_inventory(found).canonical) <= contract.MAX_MANIFEST_BYTES
        for name, body in frames("files.publication.begin", found).items():
            largest = max(largest, len(body))
            assert transport_admits(body), (name, len(body))
    assert largest <= MAX_REQUEST_BYTES - 4096


def test_no_valid_manifest_can_pass_the_transport_cap() -> None:
    """The proof the sweep above only samples; why byte equality is unreachable.

    A non-ASCII character costs at most three encoded bytes for each canonical
    one (two bytes to `\\uXXXX`, four to a pair), an ASCII one at most one for one.
    So the encoding is longest when the least of the manifest is ASCII, which
    is with the fewest entries, each with its unavoidable ASCII.
    """
    longest_path = 4096
    entry = begin_of(1, 40)["entries"][0]
    least = len(contract.canonical_bytes({**entry, "item_id": "i", "relative_path": ""})) + 1
    widest = {**entry, "item_id": "i" * 64, "relative_path": "", "byte_length": 10**10}
    widest |= {"intent": "replace", "expected_version": "fv1_" + "a" * 64}
    most = len(contract.canonical_bytes(widest)) + 1 + longest_path
    fewest = -(-(contract.MAX_MANIFEST_BYTES - 200) // most)
    ascii_bytes = fewest * least
    bound = 3 * (contract.MAX_MANIFEST_BYTES - ascii_bytes) + ascii_bytes
    # Default separators add at most a dozen spaces an entry, far less than the
    # escapes a further entry's ASCII displaces.
    spaces = fewest * 14
    small = begin_of(1, 40)
    frame = max(map(len, frames("files.publication.begin", small).values())) - canonical_size(small)
    assert bound + spaces + frame <= MAX_REQUEST_BYTES
    # R01's 256 KiB is not safe: this manifest is under it and does not arrive.
    proposed = begin_of(63, 4012)
    assert canonical_size(proposed) < 262_144
    refused = frames("files.publication.begin", proposed)
    assert not transport_admits(refused["direct, ASCII, compact"])
    assert not admitted_by_the_application(proposed)


@pytest.mark.parametrize("char", ["\x01", "\x7f", "é", "😀", '"', "\\"])
def test_a_full_stage_call_fits_every_real_frame(char: str) -> None:
    """32 items sharing the whole text bound, escaped as badly as it can be."""
    each = contract.MAX_STAGE_TEXT_BYTES // contract.MAX_STAGE_ITEMS // len(char.encode())
    payload = {
        "publication_id": f"fwpub_{'a' * 64}",
        "manifest_sha256": "a" * 64,
        "items": [
            {
                "item_id": f"{at:02d}{'a' * 62}",
                "issuance_id": "a" * 64,
                "expected_generation": 64,
                "text": char * each,
            }
            for at in range(contract.MAX_STAGE_ITEMS)
        ],
    }
    assert validator("stage.request").is_valid(payload)
    for name, body in frames("files.publication.stage", payload).items():
        assert transport_admits(body), (name, len(body))
    bare = [{**item, "text": ""} for item in payload["items"]]
    metadata = len(json.dumps(bare, separators=(",", ":")))
    assert metadata < contract.MAX_STAGE_METADATA_BYTES


def test_refusal_details_map_to_existing_public_codes() -> None:
    public = {code.value for code in ErrorCode}
    assert all(row["code"] in public for row in TABLES["errors"].values())
    details = set(TABLES["errors"])
    raised = {
        vector["expect"]["error"]["code"]
        for vector in VECTORS["inventory"]
        if "error" in vector["expect"]
    }
    assert raised <= details
    known = {detail.value for detail in SafeDetail}
    # The additive `SafeDetail` delta is admitted (WP6), but for the denial, whose
    # public answer says nothing beyond its code.
    assert set(TABLES["errors_delta"]) - known == details - known == {"denied"}


# ---- the names are registered, and single-file behavior is unchanged ----------------------


def test_the_five_names_are_registered_and_served_only_when_composed() -> None:
    names = set(TABLES["operations"])
    assert len(names) == 5
    assert names == {capability.value for capability in FILE_PUBLICATION_CAPABILITIES}
    assert names <= {tool.name for tool in TOOLS}
    assert names <= {capability.value for capability in _HANDLERS}
    assert names <= {capability.value for capability in _BUILDERS}
    assert {"file_publication_authoring", "file_publication_read"} <= {p.value for p in Purpose}

    def unit_of_work() -> UnitOfWork:  # never called
        raise AssertionError

    service = ApplicationService(unit_of_work=unit_of_work, limits=DEFAULT_LIMITS)
    served = service.available_capabilities
    assert not FILE_PUBLICATION_CAPABILITIES & served
    assert build_file_transfer_routes.__module__ == "my_pa.adapters.http.files_transfer"


def test_the_single_file_refusal_vocabulary_has_no_publication_token() -> None:
    assert contract.StrategyRefusal.CODE not in {reason.value for reason in FilesReason}
    assert len(FilesReason) == 14


@pytest.mark.parametrize(
    ("name", "payload"),
    [
        ("files.write_text", {"path": "a.txt", "text": "x"}),
        ("files.write_text", {"path": "a.txt/", "text": "x"}),  # the tolerated alias stays
        ("files.write_text", {"path": "e\u0301.txt", "text": "x"}),  # and so do NFD names
        ("files.upload.begin", {"path": "a.bin", "expected_version": None}),
        ("files.upload.begin", {"path": "a.bin", "size": 1, "sha256": "a" * 64}),
        ("files.upload.finalize", {"upload_id": "fwupl_abcdefgh", "length": 1, "sha256": "a" * 64}),
        ("files.upload.abort", {"upload_id": "fwupl_abcdefgh"}),
    ],
)
def test_a_legacy_payload_is_still_admitted_and_takes_no_publication_field(
    name: str, payload: dict[str, Any]
) -> None:
    build = _BUILDERS[Capability(name)]
    legacy = {"workspace_id": "mcp", "idempotency_key": "synthetic-key", **payload}
    assert build(legacy).capability is Capability(name)
    for extra in ("publication_id", "publication", "replacement_strategy", "request_key"):
        with pytest.raises((TypeError, InvalidRequestError)):
            build({**legacy, extra: "x"})


def test_the_17_single_file_tools_are_byte_identical_to_the_baseline() -> None:
    """The digest was computed from `5ca3547e` itself, not from this tree.

    Every tool's envelope lists every purpose, so the two WP6 added are taken out
    of it first: they are the whole difference.
    """
    tools = [
        tool.model_dump(mode="json", by_alias=True)
        for tool in TOOLS
        if tool.name.startswith("files.") and not tool.name.startswith("files.publication.")
    ]
    assert len(tools) == 17
    for tool in tools:
        purposes = tool["inputSchema"]["$defs"]["Purpose"]["enum"]
        assert purposes[-2:] == ["file_publication_read", "file_publication_authoring"]
        del purposes[-2:]
    encoded = json.dumps(tools, sort_keys=True, separators=(",", ":")).encode()
    assert hashlib.sha256(encoded).hexdigest() == TABLES["baseline_files_tools_sha256"]

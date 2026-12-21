"""The WP1 contract of native file publications: schemas, tables and golden vectors.

Schema and fixture conformance only. No server implements these operations: the
tests at the end hold that they are registered, composed and served nowhere.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from functools import cache
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from tests.contract.files_publication.build_contract import render
from tests.contract.files_publication.model import Model

from my_pa.adapters.http.files_transfer import build_file_transfer_routes
from my_pa.adapters.mcp.tools import TOOLS
from my_pa.adapters.normalization import _BUILDERS, MAX_REQUEST_BYTES
from my_pa.application.errors import InvalidRequestError, SafeDetail
from my_pa.application.service import _HANDLERS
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


@pytest.mark.parametrize("vector", cases("wire"))
def test_wire_vector(vector: dict[str, Any]) -> None:
    errors = list(validator(vector["schema"]).iter_errors(vector["payload"]))
    assert (not errors) is vector["valid"], errors


# ---- bounds and vocabulary ------------------------------------------------------------


def test_the_largest_manifest_fits_the_transport_in_every_encoding() -> None:
    """The bound's reason: at 252 KiB no valid begin exceeds `MAX_REQUEST_BYTES`."""

    def request(count: int, path_bytes: int) -> dict[str, Any]:
        parts, left = [], path_bytes - 4
        while left > 1:
            size = min(left, 254) // 2 * 2
            parts.append("é" * (size // 2))
            left -= size + 1
        prefix = "/".join(parts)
        entries = [
            {
                "item_id": f"i{at}",
                "relative_path": f"{prefix}/{at:03d}",
                "byte_length": 1,
                "sha256": "a" * 64,
                "intent": "create",
            }
            for at in range(count)
        ]
        return {
            "workspace_id": "mcp",
            "destination_root": "",
            "schema_version": 1,
            "request_key": f"fpk1_1798000000_{'0' * 32}",
            "entries": entries,
        }

    def canonical_size(found: dict[str, Any]) -> int:
        kept = {name: value for name, value in found.items() if name != "request_key"}
        return len(contract.canonical_bytes(kept))

    worst = 0
    for count in range(56, 72):
        fixed = canonical_size(request(count, 6)) - 6 * count
        found = request(count, min(4090, (contract.MAX_MANIFEST_BYTES - fixed) // count))
        assert len(parse_inventory(found).canonical) <= contract.MAX_MANIFEST_BYTES
        worst = max(worst, len(json.dumps(found, separators=(",", ":"))))
    assert 740_000 < worst <= MAX_REQUEST_BYTES - 4096
    # The bound R01 proposed is not reachable: this manifest is under 256 KiB.
    proposed = request(63, 4012)
    assert canonical_size(proposed) < 262_144
    assert len(json.dumps(proposed, separators=(",", ":"))) > MAX_REQUEST_BYTES


def test_a_full_stage_call_fits_the_transport_and_never_reaches_its_metadata_bound() -> None:
    item = {"item_id": "a" * 64, "issuance_id": "a" * 64, "expected_generation": 64, "text": ""}
    metadata = contract.MAX_STAGE_ITEMS * (len(json.dumps(item, separators=(",", ":"))) + 1)
    assert metadata < contract.MAX_STAGE_METADATA_BYTES
    assert 6 * contract.MAX_STAGE_TEXT_BYTES + metadata + 4096 <= MAX_REQUEST_BYTES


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
    # The additive `SafeDetail` delta, stated so that it cannot grow unnoticed.
    assert sorted(details - known) == TABLES["errors_delta"]


# ---- nothing is registered, and single-file behavior is unchanged ----------------------


def test_no_publication_name_is_registered_anywhere() -> None:
    names = set(TABLES["operations"])
    assert len(names) == 5
    assert not names & {capability.value for capability in Capability}
    assert not names & {tool.name for tool in TOOLS}
    assert not names & {capability.value for capability in {*_HANDLERS, *_BUILDERS}}
    assert not {"file_publication_authoring", "file_publication_read"} & {p.value for p in Purpose}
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
    """The digest was computed from `5ca3547e` itself, not from this tree."""
    tools = [
        tool.model_dump(mode="json", by_alias=True)
        for tool in TOOLS
        if tool.name.startswith("files.")
    ]
    assert len(tools) == 17
    encoded = json.dumps(tools, sort_keys=True, separators=(",", ":")).encode()
    assert hashlib.sha256(encoded).hexdigest() == TABLES["baseline_files_tools_sha256"]

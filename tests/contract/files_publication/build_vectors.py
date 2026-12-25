"""Write `vectors.json`: hand-stated cases, digests taken from the TypeScript client.

    python -m tests.contract.files_publication.build_vectors   (needs Node 22.6+)

Every expected outcome is stated here by hand. Only `manifest_sha256` and the
canonical size are filled in, from `client.ts`, so the Python reference is
checked against another implementation's output and never against its own.
"""

# ruff: noqa: ANN401, S607 - tables of literal JSON, one row to a line
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

HERE = Path(__file__).parent
T0 = 1_798_000_000
KEY = f"fpk1_{T0}_{'0123456789abcdef' * 2}"
EMPTY = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
A, B, V, V2 = "a" * 64, "b" * 64, "fv1_" + "c" * 64, "fv1_" + "d" * 64
D1, D2 = "1" * 64, "2" * 64
DAY = 86400


def e(item: str, path: Any, length: Any = 1, sha: Any = A, **more: Any) -> dict[str, Any]:
    entry = {
        "item_id": item,
        "relative_path": path,
        "byte_length": length,
        "sha256": sha,
        "intent": "create",
        **more,
    }
    return {name: value for name, value in entry.items() if value != "<absent>"}


def r(*entries: Any, **more: Any) -> dict[str, Any]:
    request = {
        "workspace_id": "mcp",
        "destination_root": "pub",
        "schema_version": 1,
        "request_key": KEY,
        "entries": list(entries),
        **more,
    }
    return {name: value for name, value in request.items() if value != "<absent>"}


def replace(item: str, path: str, version: Any = V, **more: Any) -> dict[str, Any]:
    return e(item, path, intent="replace", expected_version=version, **more)


inventory: list[dict[str, Any]] = []


def ok(
    name: str, acs: str, request: Any, files: int, parents: int, total: int, **more: Any
) -> None:
    inventory.append(
        {
            "id": name,
            "ac": acs.split(),
            "request": request,
            "schema": "valid",
            "expect": {"files": files, "parents": parents, "total_bytes": total},
            **more,
        }
    )


def bad(
    name: str,
    acs: str,
    request: Any,
    field: str,
    code: str,
    index: int | None = None,
    schema: str = "invalid",
    **more: Any,
) -> None:
    inventory.append(
        {
            "id": name,
            "ac": acs.split(),
            "request": request,
            "schema": schema,
            "expect": {"error": {"field": field, "code": code, "index": index}},
            **more,
        }
    )


two = [e("a", "x.txt"), e("b", "d/y.txt", 5, B)]
ok(
    "inv-minimal",
    "AC-01 AC-02",
    r(e("a", "x.txt")),
    1,
    0,
    1,
    canonical=(
        '{"destination_root":"pub","entries":[{"byte_length":1,"intent":"create","item_id":"a",'
        f'"relative_path":"x.txt","sha256":"{A}"}}],"schema_version":1,"workspace_id":"mcp"}}'
    ),
)
ok(
    "inv-replace",
    "AC-01 AC-02",
    r(replace("a", "x.txt")),
    1,
    0,
    1,
    canonical=(
        f'{{"destination_root":"pub","entries":[{{"byte_length":1,"expected_version":"{V}",'
        f'"intent":"replace","item_id":"a","relative_path":"x.txt","sha256":"{A}"}}],'
        '"schema_version":1,"workspace_id":"mcp"}'
    ),
)
ok("inv-order-1", "AC-02", r(*two), 2, 1, 6, same_as="order")
ok("inv-order-2-reversed", "AC-02", r(*reversed(two)), 2, 1, 6, same_as="order")
ok(
    "inv-other-key-same-digest",
    "AC-02",
    r(*two, request_key=f"fpk1_{T0 + 1}_{'f' * 32}"),
    2,
    1,
    6,
    same_as="order",
)
ok(
    "inv-one-digest-changed",
    "AC-02",
    r(two[0], e("b", "d/y.txt", 5, A)),
    2,
    1,
    6,
    differs_from="order",
)
ok("inv-root-changed", "AC-02", r(*two, destination_root="pub2"), 2, 1, 6, differs_from="order")
ok("inv-workspace-changed", "AC-02", r(*two, workspace_id="work"), 2, 1, 6, differs_from="order")
ok("inv-intent-changed", "AC-02", r(replace("a", "x.txt"), two[1]), 2, 1, 6, differs_from="order")
ok(
    "inv-version-changed",
    "AC-02",
    r(replace("a", "x.txt", V2)),
    1,
    0,
    1,
    differs_from="inv-replace",
)
ok(
    "inv-ascii-byte-order",
    "AC-02",
    r(*[e(i, f"{n}") for n, i in enumerate(["b", "a.b", "a-b", "a_b", "A", "a0", "a", "10", "9"])]),
    9,
    0,
    9,
    order=["10", "9", "A", "a", "a-b", "a.b", "a0", "a_b", "b"],
)
ok("inv-empty-file", "AC-01", r(e("a", "empty", 0, EMPTY)), 1, 0, 0)
ok("inv-workspace-root", "AC-01", r(e("a", "x"), destination_root=""), 1, 0, 1)
ok("inv-unicode-nfc", "AC-01 AC-02", r(e("a", "日本/été.txt"), e("b", "ガ/😀.bin")), 2, 2, 2)
ok("inv-escaped-names", "AC-02", r(e("a", 'q"uote.txt'), e("b", "ls\u2028ps\u2029.txt")), 2, 0, 2)
ok("inv-case-distinct", "AC-02", r(e("a", "A.txt"), e("b", "a.txt")), 2, 0, 2)
ok(
    "inv-sibling-prefix-is-not-a-parent",
    "AC-02",
    r(e("a", "a/b"), e("b", "a.b"), e("c", "a/bc")),
    3,
    1,
    3,
)
ok(
    "inv-negative-zero-length",
    "AC-02",
    None,
    1,
    0,
    0,
    same_as_text=True,
    request_text=json.dumps(r(e("a", "x", 0, EMPTY))).replace(
        '"byte_length": 0', '"byte_length": -0'
    ),
)

bad("inv-not-an-object", "AC-02", [], "request", "type")
bad("inv-unknown-envelope-field", "AC-02", r(*two, dry_run=True), "request", "unknown_field")
# Who may watch is the operator's to say, never the creator's.
bad("inv-observer-field", "AC-02", r(*two, observers=["client-two"]), "request", "unknown_field")
bad("inv-missing-key", "AC-02", r(*two, request_key="<absent>"), "request", "missing_field")
bad(
    "inv-schema-version-2",
    "AC-02 AC-12",
    r(*two, schema_version=2),
    "schema_version",
    "unsupported_schema_version",
)
bad(
    "inv-schema-version-string",
    "AC-02",
    r(*two, schema_version="1"),
    "schema_version",
    "unsupported_schema_version",
)
bad(
    "inv-schema-version-true",
    "AC-02",
    r(*two, schema_version=True),
    "schema_version",
    "unsupported_schema_version",
)
bad("inv-workspace-shape", "AC-02", r(*two, workspace_id="Mcp"), "workspace_id", "invalid_value")
bad("inv-key-shape", "AC-02", r(*two, request_key="my-key"), "request_key", "invalid_value")
bad(
    "inv-key-trailing-newline",
    "AC-02",
    r(*two, request_key=KEY + "\n"),
    "request_key",
    "invalid_value",
)
bad(
    "inv-key-uppercase-hex",
    "AC-02",
    r(*two, request_key=KEY.upper()),
    "request_key",
    "invalid_value",
)
bad("inv-entries-object", "AC-02", r(*two, entries={}), "entries", "type")
bad("inv-empty", "AC-02 AC-03", r(), "entries", "empty_manifest")
bad("inv-entry-null", "AC-02", r(two[0], None), "entries", "type", 1)
bad(
    "inv-entry-unknown-field",
    "AC-02",
    r(two[0], e("b", "y", bearer="x")),
    "request",
    "unknown_field",
    1,
)
bad(
    "inv-entry-missing-field",
    "AC-02",
    r(e("a", "x", sha="<absent>")),
    "request",
    "missing_field",
    0,
)
for name, value in [
    ("empty", ""),
    ("leading-dot", ".a"),
    ("non-ascii", "é"),
    ("slash", "a/b"),
    ("newline", "a\n"),
    ("number", 7),
    ("65-characters", "a" * 65),
]:
    bad(f"inv-item-id-{name}", "AC-02 AC-03", r(e(value, "x")), "item_id", "invalid_value", 0)
ok("inv-item-id-64-characters", "AC-03", r(e("a" * 64, "x")), 1, 0, 1)
bad(
    "inv-duplicate-id",
    "AC-02",
    r(e("a", "x"), e("a", "y")),
    "item_id",
    "duplicate_item_id",
    1,
    "valid",
)
bad(
    "inv-duplicate-path",
    "AC-02",
    r(e("a", "x"), e("b", "x")),
    "relative_path",
    "duplicate_path",
    1,
    "valid",
)
bad(
    "inv-file-is-parent",
    "AC-02",
    r(e("a", "d"), e("b", "d/x")),
    "relative_path",
    "path_collision",
    0,
    "valid",
)
bad(
    "inv-file-is-parent-later",
    "AC-02",
    r(e("a", "d/e/x"), e("b", "d/e")),
    "relative_path",
    "path_collision",
    1,
    "valid",
)
bad(
    "inv-duplicate-id-before-path",
    "AC-02",
    r(e("a", "x"), e("a", "x")),
    "item_id",
    "duplicate_item_id",
    1,
    "valid",
)
for name, value in [
    ("absolute", "/x"),
    ("parent", "a/../x"),
    ("dot", "./x"),
    ("double-slash", "a//x"),
    ("backslash", "a\\x"),
    ("nul", "a\x00"),
    ("newline", "a\nb"),
    ("delete", "a\x7f"),
    ("control-directory", ".my-pa/x"),
    ("reserved-any-case", "d/@EADIR"),
    ("reserved-nested", "a/#Recycle/x"),
    ("only-slash", "/"),
    ("component-256-bytes", "a" * 256),
    ("lone-surrogate", "a\ud800"),
]:
    bad(f"inv-path-{name}", "AC-02", r(e("a", value)), "relative_path", "invalid_path", 0, "valid")
bad("inv-path-empty", "AC-02", r(e("a", "")), "relative_path", "invalid_path", 0)
bad("inv-path-number", "AC-02", r(e("a", 7)), "relative_path", "invalid_path", 0)
ok("inv-path-component-255-bytes", "AC-03", r(e("a", "a" * 255)), 1, 0, 1)
ok("inv-path-component-255-bytes-utf8", "AC-03", r(e("a", "é" * 127 + "a")), 1, 0, 1)
bad(
    "inv-path-component-256-bytes-utf8",
    "AC-03",
    r(e("a", "é" * 128)),
    "relative_path",
    "invalid_path",
    0,
    "valid",
)
_deep = "/".join(["p" * 254] * 16)  # 4,079 bytes
ok("inv-full-path-4096-bytes", "AC-03", r(e("a", "f" * 16), destination_root=_deep), 1, 0, 1)
bad(
    "inv-full-path-4097-bytes",
    "AC-03",
    r(e("a", "f" * 17), destination_root=_deep),
    "relative_path",
    "invalid_path",
    0,
    "valid",
)
bad(
    "inv-root-dotdot",
    "AC-02",
    r(*two, destination_root="../x"),
    "destination_root",
    "invalid_path",
    None,
    "valid",
)
bad(
    "inv-root-trailing-slash-alias",
    "AC-02",
    r(*two, destination_root="pub/"),
    "destination_root",
    "noncanonical_name",
    None,
    "valid",
)
bad(
    "inv-path-trailing-slash-alias",
    "AC-02",
    r(e("a", "x/")),
    "relative_path",
    "noncanonical_name",
    0,
    "valid",
)
bad(
    "inv-nfd-name",
    "AC-02",
    r(e("a", "e\u0301te")),
    "relative_path",
    "noncanonical_name",
    0,
    "valid",
)
bad(
    "inv-nfd-alias-of-nfc-sibling",
    "AC-02",
    r(e("a", "é"), e("b", "e\u0301")),
    "relative_path",
    "noncanonical_name",
    1,
    "valid",
)
bad(
    "inv-singleton-angstrom-sign",
    "AC-02",
    r(e("a", "\u212b")),
    "relative_path",
    "noncanonical_name",
    0,
    "valid",
)
bad(
    "inv-hangul-jamo",
    "AC-02",
    r(e("a", "\u1100\u1161")),
    "relative_path",
    "noncanonical_name",
    0,
    "valid",
)
bad(
    "inv-unassigned-code-point",
    "AC-02",
    r(e("a", "\u0378")),
    "relative_path",
    "noncanonical_name",
    0,
    "valid",
)
for name, value in [
    ("negative", -1),
    ("string", "1"),
    ("true", True),
    ("null", None),
    ("fraction", 1.5),
]:
    bad(
        f"inv-length-{name}",
        "AC-02 AC-03",
        r(e("a", "x", value)),
        "byte_length",
        "invalid_value",
        0,
    )
bad(
    "inv-length-float-spelling",
    "AC-02",
    None,
    "byte_length",
    "invalid_value",
    0,
    "valid",
    python_only="JSON.parse cannot distinguish 1.0 from 1; a client must write integers",
    request_text=json.dumps(r(e("a", "x"))).replace('"byte_length": 1', '"byte_length": 1.0'),
)
GIB10 = 10 * 1024**3
ok("inv-length-10-gib", "AC-03", r(e("a", "x", GIB10)), 1, 0, GIB10)
bad("inv-length-10-gib-plus-1", "AC-03", r(e("a", "x", GIB10 + 1)), "byte_length", "too_large", 0)
ok("inv-total-10-gib", "AC-03", r(e("a", "x", GIB10 - 1), e("b", "y")), 2, 0, GIB10)
bad(
    "inv-total-10-gib-plus-1",
    "AC-03",
    r(e("a", "x", GIB10), e("b", "y")),
    "entries",
    "total_too_large",
    None,
    "valid",
)
bad("inv-sha-uppercase", "AC-02", r(e("a", "x", 1, "A" * 64)), "sha256", "invalid_value", 0)
bad("inv-sha-63", "AC-02", r(e("a", "x", 1, "a" * 63)), "sha256", "invalid_value", 0)
bad(
    "inv-intent-append",
    "AC-02 AC-12",
    r(e("a", "x", intent="append")),
    "intent",
    "invalid_value",
    0,
)
bad(
    "inv-replace-without-version",
    "AC-02",
    r(e("a", "x", intent="replace")),
    "expected_version",
    "missing_field",
    0,
)
bad(
    "inv-replace-malformed-version",
    "AC-02",
    r(replace("a", "x", "fv1_zz")),
    "expected_version",
    "invalid_value",
    0,
)
bad(
    "inv-replace-null-version",
    "AC-02",
    r(replace("a", "x", None)),
    "expected_version",
    "invalid_value",
    0,
)
bad(
    "inv-create-with-version",
    "AC-02",
    r(e("a", "x", expected_version=V)),
    "expected_version",
    "unexpected_field",
    0,
)
bad(
    "inv-create-with-null-version",
    "AC-02",
    r(e("a", "x", expected_version=None)),
    "expected_version",
    "unexpected_field",
    0,
)


def big(count: int, prefix: str = "", pad: int = 0, last: int = 0, **more: Any) -> dict[str, Any]:
    return {
        "count": count,
        "prefix": prefix,
        "pad": pad,
        "last_pad": last,
        "byte_length": 0,
        **more,
    }


ok("inv-256-files", "AC-01 AC-03", r(), 256, 0, 0, expand=big(256))
bad("inv-257-files", "AC-03", r(), "entries", "too_large", None, expand=big(257))
ok("inv-256-parents", "AC-03", r(), 256, 256, 0, expand=big(256, nested=True))
bad(
    "inv-257-parents",
    "AC-03",
    r(),
    "entries",
    "too_many_parents",
    None,
    "valid",
    expand=big(256, "top/", nested=True),
)
# Entries under one 1,000-byte prefix, padded so that the last name lands on the bound.
_prefix = "/".join(["s" * 199] * 5) + "/"
_fixed = len('{"destination_root":"pub","entries":[],"schema_version":1,"workspace_id":"mcp"}')
_entry = len('{"byte_length":0,"intent":"create","item_id":"i0000","relative_path":"","sha256":""}')
_each = _entry + 64 + len(_prefix) + 4
_count, _pad, _last = next(
    (count, pad, last)
    for count in range(256, 150, -1)
    for pad, last in [divmod(252 * 1024 - _fixed - (count - 1) - count * _each, count)]
    if pad >= 0 and pad + last + 1 <= 251  # one component, with its four digits
)
ok(
    "inv-manifest-at-bound",
    "AC-03",
    r(),
    _count,
    5,
    0,
    expand=big(_count, _prefix, _pad, _pad + _last),
    canonical_bytes=252 * 1024,
)
ok(
    "inv-manifest-bound-minus-1",
    "AC-03",
    r(),
    _count,
    5,
    0,
    expand=big(_count, _prefix, _pad, _pad + _last - 1),
    canonical_bytes=252 * 1024 - 1,
)
bad(
    "inv-manifest-bound-plus-1",
    "AC-03",
    r(),
    "entries",
    "manifest_too_large",
    None,
    "valid",
    expand=big(_count, _prefix, _pad, _pad + _last + 1),
)


def key(
    name: str,
    expect: str,
    now: int,
    retained: str | None = None,
    settled: int | None = None,
    manifest: str = D1,
) -> dict[str, Any]:
    return {
        "id": f"key-{name}",
        "ac": ["AC-02"],
        "expect": expect,
        "input": {
            "key": KEY,
            "manifest": manifest,
            "now": now,
            "retained": retained,
            "settled_at": settled,
        },
    }


request_keys = [
    key("fresh", "admit", T0),
    key("future-at-tolerance", "admit", T0 - 300),
    key("future-past-tolerance", "request_key_in_future", T0 - 301),
    key("first-use-at-24h", "admit", T0 + DAY),
    key("first-use-past-24h", "expired_intent", T0 + DAY + 1),
    key("replay-open", "replay", T0 + 5, D1),
    key("replay-open-past-24h", "replay", T0 + 3 * DAY, D1),
    key("replay-after-clock-step-back", "replay", T0 - 5000, D1),
    key("changed-inventory", "intent_conflict", T0 + 5, D1, manifest=D2),
    key("changed-inventory-past-24h", "intent_conflict", T0 + 3 * DAY, D1, manifest=D2),
    key("settled-at-30d", "replay", T0 + 31 * DAY, D1, T0 + DAY),
    key("settled-past-30d-unswept", "expired_intent", T0 + 31 * DAY + 1, D1, T0 + DAY),
    key("changed-past-30d-unswept", "expired_intent", T0 + 31 * DAY + 1, D1, T0 + DAY, D2),
    key("purged", "expired_intent", T0 + 40 * DAY),
    key("restored-stale-client", "expired_intent", T0 + 90 * DAY),
]

LOST = "INSTALLED_VERSION_UNVERIFIED"
STRATEGY = "UNSUPPORTED_REPLACEMENT_STRATEGY"
DISPLACED = "EXTERNAL_CHANGE_DISPLACED"
LATE = "approval_expired"


def s(
    name: str,
    expect: str,
    items: list[Any],
    parents: tuple[str, ...] = (),
    fence: str | None = None,
    terminal: bool = True,
) -> dict[str, Any]:
    pairs = [item if isinstance(item, list) else [item, None] for item in items]
    return {
        "id": f"settle-{name}",
        "ac": ["AC-11"],
        "expect": {"state": expect, "terminal": terminal},
        "input": {"items": pairs, "parents": list(parents), "fence": fence},
    }


settlement = [
    s("all-verified", "VERIFIED", ["verified"] * 3, ("reused", "created")),
    s("all-verified-despite-late-cancel", "VERIFIED", ["verified"], fence="cancelled"),
    s("one-pending-of-two", "AWAITING_APPROVAL", ["verified", "pending_approval"], terminal=False),
    s(
        "pending-beats-indeterminate",
        "AWAITING_APPROVAL",
        ["indeterminate", "pending_approval"],
        terminal=False,
    ),
    s("pending-parent", "AWAITING_APPROVAL", ["waiting_parent"], ("pending",), terminal=False),
    s("unobserved-install-is-pending", "APPLYING", ["applied_unverified"], terminal=False),
    s("retryable-is-pending", "APPLYING", ["verified", "retryable_error"], terminal=False),
    s("lost-observation", "PARTIAL", [["applied_unverified", LOST]]),
    s("indeterminate-only", "PARTIAL", ["indeterminate"]),
    s("indeterminate-parent", "PARTIAL", ["cancelled"], ("indeterminate",)),
    s("mixed", "PARTIAL", ["verified", "conflict"]),
    s("created-parent-only", "PARTIAL", ["denied"], ("created",)),
    s("created-parent-then-cancel", "PARTIAL", ["cancelled"], ("created",), "cancelled"),
    s("reused-parent-is-no-mutation", "FAILED", ["denied"], ("reused",)),
    s("reused-parent-then-cancel", "CANCELLED", ["cancelled"], ("reused",), "cancelled"),
    s("all-denied", "FAILED", ["denied", "denied"]),
    s("all-approvals-expired", "FAILED", ["expired", "expired"]),
    s("publication-expired", "EXPIRED", ["expired"], fence="expired"),
    s("cancelled", "CANCELLED", ["cancelled", "cancelled"], ("cancelled",), "cancelled"),
    s("cancel-after-denial", "CANCELLED", ["denied", "cancelled"], fence="cancelled"),
    s("strategy-refused-alone", "FAILED", [["refused", STRATEGY]]),
    s("displaced-conflict-alone", "PARTIAL", [["conflict", DISPLACED]]),
    s("displaced-conflict-with-verified-sibling", "PARTIAL", ["verified", ["conflict", DISPLACED]]),
    s("version-conflict-alone", "FAILED", [["conflict", "version_conflict"]]),
    s("strategy-refused-with-verified-sibling", "PARTIAL", ["verified", ["refused", STRATEGY]]),
    s("strategy-refused-with-created-parent", "PARTIAL", [["refused", STRATEGY]], ("created",)),
    s("strategy-refused-with-reused-parent", "FAILED", [["refused", STRATEGY]], ("reused",)),
    s(
        "strategy-refused-with-pending-sibling",
        "AWAITING_APPROVAL",
        [["refused", STRATEGY], "pending_approval"],
        terminal=False,
    ),
    s("parent-externally-changed", "FAILED", ["conflict"], ("externally_changed",)),
    s("approvals-expired-with-reasons", "FAILED", [["expired", LATE], ["expired", LATE]]),
    s("approvals-expired-reused-parent", "FAILED", [["expired", LATE]], ("reused",)),
    s("approvals-expired-created-parent", "PARTIAL", [["expired", LATE]], ("created",)),
    s("approvals-expired-applied-sibling", "PARTIAL", ["verified", ["expired", LATE]]),
    s(
        "approvals-expired-one-still-pending",
        "AWAITING_APPROVAL",
        [["expired", LATE], "pending_approval"],
        terminal=False,
    ),
    s("publication-expired-created-parent", "PARTIAL", ["expired"], ("created",), "expired"),
    s("publication-expired-applied-sibling", "PARTIAL", ["verified", "expired"], fence="expired"),
    s("refused-with-indeterminate-sibling", "PARTIAL", [["refused", STRATEGY], "indeterminate"]),
    s(
        "refused-with-unverified-sibling",
        "PARTIAL",
        [["refused", STRATEGY], ["applied_unverified", LOST]],
    ),
]


def do(op: str, at: int, expect: dict[str, Any], **args: Any) -> dict[str, Any]:
    return {"op": op, "at": at, "args": args, "expect": expect}


def ticket(item: str, issuance: str, generation: int, **more: Any) -> dict[str, Any]:
    return {
        "item_id": item,
        "issuance_id": issuance,
        "expected_generation": generation,
        "request_ticket": True,
        **more,
    }


def text(item: str, issuance: str, value: str = "t", **more: Any) -> dict[str, Any]:
    return {
        "item_id": item,
        "issuance_id": issuance,
        "expected_generation": 0,
        "text": value,
        **more,
    }


def stage(at: int, items: list[dict[str, Any]], *results: Any) -> dict[str, Any]:
    wanted = [x if isinstance(x, dict) else {"disposition": x} for x in results]
    return do("stage", at, {"results": wanted}, manifest=D1, items=items)


def begin(*items: str, parents: tuple[str, ...] = ()) -> dict[str, Any]:
    return do(
        "begin",
        0,
        {"replayed": False, "state": "OPEN"},
        key=KEY,
        manifest=D1,
        items=list(items),
        parents=list(parents),
    )


def sealed(*items: str, parents: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    return [
        begin(*items, parents=parents),
        stage(1, [text(i, f"issue-{i}") for i in items], *["STAGED"] * len(items)),
        do("finalize", 2, {"state": "SEALED", "joined": False}, manifest=D1),
    ]


def rotated(count: int) -> list[dict[str, Any]]:
    """Issue generations 1 to `count` of item `a`, one a second."""
    return [
        stage(n, [ticket("a", f"id-{n}", n - 1)], {"disposition": "ISSUED", "generation": n})
        for n in range(1, count + 1)
    ]


KEY2 = f"fpk1_{T0}_{'fedcba9876543210' * 2}"
FIRST = {"disposition": "ISSUED", "generation": 1, "token": True}
AGAIN = {"disposition": "ALREADY_ISSUED", "generation": 1, "token": None}
LIMITED = {"disposition": "ROTATION_LIMIT", "generation": 64, "token": None}
#: One success of each kind among one refusal of each kind.
MIXED = [
    text("a", "same"),
    ticket("c", "same", 1),
    text("zz", "same"),
    ticket("b", "same", 0),
    ticket("d", "same", 7),
]
claim = do("claim", 3, {"claimed": True})
IN_FLIGHT = {"disposition": "CANCEL_REQUESTED", "reason": "APPLY_IN_FLIGHT"}


def t(name: str, acs: str, *steps: Any) -> dict[str, Any]:
    flat = [step for part in steps for step in (part if isinstance(part, list) else [part])]
    return {"id": f"tr-{name}", "ac": acs.split(), "steps": flat}


transitions = [
    t(
        "begin-lost-reply-replays",
        "AC-02 AC-11",
        begin("a"),
        do("begin", 9, {"replayed": True, "state": "OPEN"}, key=KEY, manifest=D1, items=["a"]),
    ),
    t(
        "begin-changed-digest-conflicts",
        "AC-02",
        begin("a"),
        do("begin", 9, {"error": "intent_conflict"}, key=KEY, manifest=D2, items=["a"]),
    ),
    t(
        "begin-same-key-other-client-is-another-record",
        "AC-02",
        begin("a"),
        do(
            "begin",
            9,
            {"replayed": False, "state": "OPEN"},
            key=KEY,
            manifest=D2,
            items=["a"],
            creator="client-b",
        ),
    ),
    t(
        "text-replay-and-mismatch",
        "AC-01 AC-11",
        begin("a"),
        stage(1, [text("a", "id-1")], "STAGED"),
        stage(2, [text("a", "id-1")], "STAGED"),
        stage(3, [text("a", "id-2")], "STAGED"),
        stage(4, [text("a", "id-3", "other", matches=False)], "INTENT_CONFLICT"),
    ),
    t(
        "text-digest-mismatch-is-per-item",
        "AC-01 AC-11",
        begin("a", "b"),
        stage(
            1, [text("a", "id-1", matches=False), text("b", "id-2")], "DIGEST_MISMATCH", "STAGED"
        ),
        do("finalize", 2, {"error": "stages_incomplete", "unstaged": 1}, manifest=D1),
    ),
    t(
        "ticket-lost-reply",
        "AC-02 AC-11",
        begin("a"),
        stage(
            1, [ticket("a", "id-1", 0)], {"disposition": "ISSUED", "generation": 1, "token": True}
        ),
        stage(
            2,
            [ticket("a", "id-1", 0)],
            {"disposition": "ALREADY_ISSUED", "generation": 1, "token": None},
        ),
    ),
    t(
        "ticket-rotation-and-late-duplicates",
        "AC-02 AC-11",
        begin("a"),
        stage(1, [ticket("a", "id-1", 0)], "ISSUED"),
        do("write", 2, {"disposition": "RECEIVING"}, item="a", generation=1, offset=10),
        stage(
            3, [ticket("a", "id-2", 1)], {"disposition": "ISSUED", "generation": 2, "offset": 10}
        ),
        stage(
            4, [ticket("a", "id-3", 2)], {"disposition": "ISSUED", "generation": 3, "offset": 10}
        ),
        do(
            "write",
            5,
            {"disposition": "SUPERSEDED", "generation": 3},
            item="a",
            generation=2,
            offset=20,
        ),
        do("write", 6, {"disposition": "RECEIVING"}, item="a", generation=3, offset=30),
        stage(
            7,
            [ticket("a", "id-1", 0)],
            {
                "disposition": "SUPERSEDED",
                "issued_generation": 1,
                "generation": 3,
                "offset": 30,
                "token": None,
            },
        ),
        stage(
            8,
            [ticket("a", "id-2", 1)],
            {"disposition": "SUPERSEDED", "issued_generation": 2, "generation": 3, "token": None},
        ),
        do("complete", 9, {"disposition": "SUPERSEDED"}, item="a", generation=1),
        do("complete", 10, {"disposition": "STAGED"}, item="a", generation=3),
        do("complete", 11, {"disposition": "STAGED"}, item="a", generation=3),
    ),
    t(
        "ticket-stale-compare",
        "AC-02",
        begin("a"),
        stage(1, [ticket("a", "id-1", 0)], "ISSUED"),
        stage(
            2,
            [ticket("a", "id-2", 0)],
            {"disposition": "GENERATION_CONFLICT", "generation": 1, "token": None},
        ),
        stage(3, [ticket("a", "id-2", 1)], {"disposition": "ISSUED", "generation": 2}),
    ),
    t(
        "ticket-id-reused-for-other-fields",
        "AC-02",
        begin("a", "b"),
        stage(1, [ticket("a", "id-1", 0)], "ISSUED"),
        stage(2, [ticket("a", "id-1", 1)], {"disposition": "INTENT_CONFLICT", "token": None}),
        # C01: `b` never used this id. R01 expected INTENT_CONFLICT here.
        stage(
            3, [ticket("b", "id-1", 0)], {"disposition": "ISSUED", "generation": 1, "token": True}
        ),
    ),
    t(
        "ticket-expiry",
        "AC-11",
        begin("a"),
        stage(1, [ticket("a", "id-1", 0, ttl=300)], "ISSUED"),
        stage(300, [ticket("a", "id-1", 0, ttl=300)], "ALREADY_ISSUED"),
        stage(
            301, [ticket("a", "id-1", 0, ttl=300)], {"disposition": "TICKET_EXPIRED", "token": None}
        ),
        do("write", 302, {"disposition": "TICKET_EXPIRED"}, item="a", generation=1, offset=5),
        stage(303, [ticket("a", "id-2", 1)], {"disposition": "ISSUED", "generation": 2}),
    ),
    t(
        "ticket-rotation-limit",
        "AC-03",
        begin("a"),
        [
            stage(n, [ticket("a", f"id-{n}", n - 1)], {"disposition": "ISSUED", "generation": n})
            for n in range(1, 65)
        ],
        stage(65, [ticket("a", "id-65", 64)], {"disposition": "ROTATION_LIMIT", "token": None}),
    ),
    t(
        "stage-envelope-refused-before-work",
        "AC-02",
        begin("a", "b"),
        do(
            "stage",
            1,
            {"error": "duplicate_item_id"},
            manifest=D1,
            items=[text("a", "id-1"), text("a", "id-2")],
        ),
        do(
            "stage",
            2,
            {"error": "missing_field"},
            manifest=D1,
            items=[text("a", "id-1"), text("b", "")],
        ),
        do("stage", 3, {"error": "intent_conflict"}, manifest=D2, items=[text("a", "id-1")]),
        do("status", 4, {"rows": ["a", "b"], "states": ["declared", "declared"]}),
    ),
    t(
        "stage-mixed-list-and-its-replay",
        "AC-01 AC-11",
        begin("a", "b"),
        stage(
            1,
            [text("a", "id-1"), ticket("b", "id-2", 0), text("zz", "id-3")],
            {"index": 0, "disposition": "STAGED"},
            {"index": 1, "disposition": "ISSUED"},
            {"index": 2, "disposition": "UNKNOWN_ITEM"},
        ),
        stage(
            2,
            [ticket("b", "id-2", 0), text("a", "id-1")],
            {"index": 0, "disposition": "ALREADY_ISSUED", "token": None},
            {"index": 1, "disposition": "STAGED"},
        ),
    ),
    # C01: an issuance is `(publication, item, issuance_id)`.
    t(
        "issuance-id-shared-by-two-items",
        "AC-01 AC-02",
        begin("a", "b"),
        stage(
            1,
            [ticket("a", "same", 0), ticket("b", "same", 0)],
            FIRST | {"index": 0},
            FIRST | {"index": 1},
        ),
        stage(2, [ticket("a", "same", 0), ticket("b", "same", 0)], AGAIN, AGAIN),
        stage(3, [ticket("a", "next", 1)], {"disposition": "ISSUED", "generation": 2}),
    ),
    t(
        "issuance-id-shared-then-one-item-changes",
        "AC-02",
        begin("a", "b"),
        stage(1, [ticket("a", "same", 0), ticket("b", "same", 0)], FIRST, FIRST),
        stage(
            2,
            [ticket("a", "same", 0, ttl=600), ticket("b", "same", 0)],
            {"disposition": "INTENT_CONFLICT", "token": None},
            AGAIN,
        ),
        stage(3, [ticket("a", "same", 0)], AGAIN),
    ),
    t(
        "issuance-id-shared-stale-after-rotation",
        "AC-02 AC-11",
        begin("a", "b"),
        stage(1, [ticket("a", "same", 0), ticket("b", "same", 0)], FIRST, FIRST),
        stage(2, [ticket("a", "next", 1)], {"disposition": "ISSUED", "generation": 2}),
        stage(
            3,
            [ticket("b", "same", 0), ticket("a", "same", 0)],
            AGAIN | {"index": 0, "item_id": "b"},
            {
                "index": 1,
                "item_id": "a",
                "disposition": "SUPERSEDED",
                "issued_generation": 1,
                "generation": 2,
                "token": None,
            },
        ),
    ),
    t(
        "issuance-id-shared-by-text-and-ticket",
        "AC-01 AC-02",
        begin("a", "b"),
        stage(1, [text("a", "same"), ticket("b", "same", 0)], "STAGED", FIRST),
        stage(2, [text("a", "same"), ticket("b", "same", 0)], "STAGED", AGAIN),
        stage(3, [text("a", "same", "other", matches=False)], "INTENT_CONFLICT"),
    ),
    t(
        "issuance-id-reused-in-another-publication",
        "AC-02",
        begin("a"),
        stage(1, [ticket("a", "same", 0)], FIRST),
        do("begin", 2, {"replayed": False}, key=KEY2, manifest=D1, items=["a"]),
        stage(3, [ticket("a", "same", 0, ttl=600)], FIRST),
        do("begin", 4, {"replayed": True}, key=KEY, manifest=D1, items=["a"]),
        stage(5, [ticket("a", "same", 0)], AGAIN),
    ),
    t(
        "mixed-list-retry-keeps-indices-and-siblings",
        "AC-01 AC-02 AC-11",
        begin("a", "b", "c", "d"),
        stage(1, [ticket("c", "same", 0)], FIRST),
        stage(
            2,
            MIXED,
            {"index": 0, "item_id": "a", "disposition": "STAGED"},
            {"index": 1, "item_id": "c", "disposition": "INTENT_CONFLICT", "token": None},
            {"index": 2, "item_id": "zz", "disposition": "UNKNOWN_ITEM"},
            FIRST | {"index": 3, "item_id": "b"},
            {"index": 4, "item_id": "d", "disposition": "GENERATION_CONFLICT", "generation": 0},
        ),
        stage(
            3,
            MIXED[::-1],
            {"index": 0, "item_id": "d", "disposition": "GENERATION_CONFLICT", "generation": 0},
            AGAIN | {"index": 1, "item_id": "b"},
            {"index": 2, "item_id": "zz", "disposition": "UNKNOWN_ITEM"},
            {"index": 3, "item_id": "c", "disposition": "INTENT_CONFLICT", "token": None},
            {"index": 4, "item_id": "a", "disposition": "STAGED"},
        ),
    ),
    t(
        "stage-manifest-mismatch-changes-nothing",
        "AC-02",
        begin("a", "b"),
        do(
            "stage",
            1,
            {"error": "intent_conflict"},
            manifest=D2,
            items=[ticket("a", "same", 0), text("b", "same")],
        ),
        stage(2, [ticket("a", "same", 0), text("b", "same")], FIRST, "STAGED"),
    ),
    t(
        "ticket-generations-63-64-65",
        "AC-03 AC-11",
        begin("a"),
        rotated(63),
        stage(64, [ticket("a", "id-64", 63)], {"disposition": "ISSUED", "generation": 64}),
        do("write", 65, {"disposition": "RECEIVING"}, item="a", generation=64, offset=10),
        stage(66, [ticket("a", "id-65", 64)], LIMITED | {"offset": 10}),
        # The refusal cost the live ticket nothing, and a replay is not an issuance.
        stage(
            67,
            [ticket("a", "id-64", 63)],
            {"disposition": "ALREADY_ISSUED", "generation": 64, "offset": 10, "token": None},
        ),
        stage(68, [ticket("a", "id-63", 62)], {"disposition": "SUPERSEDED", "generation": 64}),
        do("write", 69, {"disposition": "RECEIVING"}, item="a", generation=64, offset=20),
        do("complete", 70, {"disposition": "STAGED"}, item="a", generation=64),
    ),
    t(
        "ticket-limit-expired-then-inline-text",
        "AC-03 AC-11",
        begin("a"),
        rotated(64),
        stage(3664, [ticket("a", "id-64", 63)], {"disposition": "TICKET_EXPIRED", "token": None}),
        stage(3665, [ticket("a", "id-65", 64)], LIMITED),
        stage(3666, [text("a", "id-66", expected_generation=64)], "STAGED"),
        do("finalize", 3667, {"state": "SEALED"}, manifest=D1),
    ),
    t(
        "ticket-limit-expired-then-cancel-and-fresh-intent",
        "AC-03 AC-11",
        begin("a"),
        rotated(64),
        stage(3665, [ticket("a", "id-65", 64)], LIMITED),
        do("cancel", 3666, {"disposition": "CANCELLED", "changed": True}),
        do("begin", 3667, {"replayed": False}, key=KEY2, manifest=D1, items=["a"]),
        stage(3668, [ticket("a", "id-1", 0)], FIRST),
    ),
    t(
        "approvals-all-expire",
        "AC-11",
        sealed("a", "b"),
        claim,
        do(
            "outcomes",
            4,
            {"state": "AWAITING_APPROVAL", "terminal": False},
            items={"a": "pending_approval", "b": "pending_approval"},
        ),
        do(
            "outcomes",
            5,
            {"state": "AWAITING_APPROVAL", "terminal": False},
            items={"a": ["expired", LATE]},
        ),
        do("outcomes", 6, {"state": "FAILED", "terminal": True}, items={"b": ["expired", LATE]}),
    ),
    t(
        "approvals-expire-after-a-parent-was-created",
        "AC-11",
        sealed("a", parents=("p",)),
        claim,
        do(
            "outcomes",
            4,
            {"state": "AWAITING_APPROVAL", "terminal": False},
            items={"a": "pending_approval"},
            parents={"p": "created"},
        ),
        do("outcomes", 5, {"state": "PARTIAL", "terminal": True}, items={"a": ["expired", LATE]}),
    ),
    t(
        "cancel-first-then-completion",
        "AC-11",
        begin("a"),
        stage(1, [ticket("a", "id-1", 0)], "ISSUED"),
        do(
            "cancel",
            2,
            {"disposition": "CANCELLED", "changed": True, "prior_stages": {"a": "RECEIVING"}},
        ),
        do("complete", 3, {"disposition": "CANCELLED"}, item="a", generation=1),
        do("cancel", 4, {"disposition": "CANCELLED", "changed": False}),
    ),
    t(
        "completion-first-then-cancel",
        "AC-11",
        begin("a"),
        stage(1, [ticket("a", "id-1", 0)], "ISSUED"),
        do("complete", 2, {"disposition": "STAGED"}, item="a", generation=1),
        do("cancel", 3, {"disposition": "CANCELLED", "prior_stages": {"a": "STAGED"}}),
        do(
            "complete",
            4,
            {"disposition": "CANCELLED", "prior_stage": "STAGED"},
            item="a",
            generation=1,
        ),
        stage(5, [ticket("a", "id-1", 0)], {"disposition": "CANCELLED", "token": None}),
        do("finalize", 6, {"state": "CANCELLED", "joined": True}, manifest=D1),
    ),
    t(
        "sealed-refuses-late-stage",
        "AC-11",
        sealed("a"),
        stage(3, [text("a", "id-9")], {"disposition": "SEALED", "item_state": "staged"}),
        do("finalize", 4, {"state": "SEALED", "joined": True}, manifest=D1),
        do("finalize", 5, {"error": "intent_conflict"}, manifest=D2),
    ),
    t(
        "cancel-sealed-before-any-claim",
        "AC-11",
        sealed("a"),
        do("cancel", 3, {"disposition": "CANCELLED", "prior_stages": {"a": "STAGED"}}),
        do("claim", 4, {"claimed": False, "state": "CANCELLED"}),
    ),
    t(
        "cancel-after-claim-nothing-applied",
        "AC-11",
        sealed("a", "b"),
        claim,
        do("cancel", 4, IN_FLIGHT | {"changed": True}),
        do("cancel", 5, IN_FLIGHT | {"changed": False}),
        stage(6, [text("a", "id-9")], "CANCEL_REQUESTED"),
        do("outcomes", 7, {"state": "CANCELLED", "terminal": True}),
    ),
    t(
        "cancel-after-claim-one-applied",
        "AC-11",
        sealed("a", "b"),
        claim,
        do("outcomes", 4, {"state": "APPLYING", "terminal": False}, items={"a": "applying"}),
        do("cancel", 5, IN_FLIGHT),
        do("outcomes", 6, {"state": "PARTIAL", "terminal": True}, items={"a": "verified"}),
    ),
    t(
        "cancel-with-created-parent-only",
        "AC-11",
        sealed("a", parents=("d",)),
        claim,
        do(
            "outcomes",
            4,
            {"state": "APPLYING", "terminal": False},
            items={"a": "waiting_parent"},
            parents={"d": "created"},
        ),
        do("cancel", 5, IN_FLIGHT),
        do("outcomes", 6, {"state": "PARTIAL", "terminal": True}),
    ),
    t(
        "approval-pending-is-not-installed",
        "AC-01 AC-11",
        sealed("a", "b"),
        claim,
        do(
            "outcomes",
            4,
            {"state": "AWAITING_APPROVAL", "terminal": False},
            items={"a": "verified", "b": "pending_approval"},
        ),
        do("status", 5, {"rows": ["a", "b"], "states": ["verified", "pending_approval"]}),
        do("outcomes", 6, {"state": "VERIFIED", "terminal": True}, items={"b": "verified"}),
    ),
    t(
        "approval-parent-denied",
        "AC-11",
        sealed("a", parents=("d",)),
        claim,
        do(
            "outcomes",
            4,
            {"state": "AWAITING_APPROVAL", "terminal": False},
            items={"a": "waiting_parent"},
            parents={"d": "pending"},
        ),
        do(
            "outcomes",
            5,
            {"state": "FAILED", "terminal": True},
            items={"a": ["denied", "parent_unsatisfied"]},
            parents={"d": "denied"},
        ),
    ),
    t(
        "strategy-refusal-is-final",
        "AC-11 AC-12",
        sealed("a", "b"),
        claim,
        do(
            "outcomes",
            4,
            {"state": "PARTIAL", "terminal": True},
            items={"a": ["refused", STRATEGY], "b": "verified"},
        ),
        do("finalize", 5, {"state": "PARTIAL", "joined": True}, manifest=D1),
        do("cancel", 6, {"disposition": "PARTIAL", "changed": False}),
    ),
    t(
        "idle-expiry",
        "AC-11",
        begin("a"),
        stage(DAY, [text("a", "id-1")], "STAGED"),
        stage(2 * DAY, [text("a", "id-1")], "STAGED"),
        stage(
            2 * DAY + 1, [text("a", "id-1")], {"disposition": "EXPIRED", "prior_stage": "STAGED"}
        ),
    ),
    t(
        "status-pages-pin-a-revision",
        "AC-11",
        begin("a", "b", "c"),
        do("status", 1, {"rows": ["a", "b"], "revision": 1, "next_cursor": "c1.2.0"}, page_size=2),
        do("cancel", 2, {"disposition": "CANCELLED"}),
        do(
            "status",
            3,
            {"rows": ["c"], "states": ["declared"], "revision": 1, "next_cursor": None},
            page_size=2,
            cursor="c1.2.0",
        ),
        do("status", 4, {"states": ["cancelled"] * 3, "revision": 2}),
    ),
    t(
        "status-cursor-boundaries",
        "AC-11",
        begin("a", "b"),
        do("status", 1, {"next_cursor": "c1.1.0"}, page_size=1),
        do("status", 2, {"error": "invalid_cursor"}, page_size=2, cursor="c1.1.0"),
        do(
            "status",
            3,
            {"error": "invalid_cursor"},
            page_size=1,
            cursor="c1.1.0",
            states=["staged"],
        ),
        do("status", 4, {"error": "invalid_cursor"}, page_size=1, cursor="unknown"),
        do("status", 301, {"rows": ["b"]}, page_size=1, cursor="c1.1.0"),
        do("status", 302, {"error": "cursor_expired"}, page_size=1, cursor="c1.1.0"),
    ),
    t(
        "status-terminal-pages-last-for-retention",
        "AC-11",
        begin("a", "b"),
        do("cancel", 1, {"disposition": "CANCELLED"}),
        do("status", 2, {"rows": ["a"], "next_cursor": "c2.1.0"}, page_size=1),
        do("status", 30 * DAY + 1, {"rows": ["b"]}, page_size=1, cursor="c2.1.0"),
        do("status", 30 * DAY + 2, {"error": "expired_intent"}, page_size=1, cursor="c2.1.0"),
        do("begin", 30 * DAY + 2, {"error": "expired_intent"}, key=KEY, manifest=D1, items=["a"]),
    ),
    t(
        "status-of-another-creator",
        "AC-11",
        begin("a"),
        do("status", 1, {"error": "not_found"}, creator="client-b"),
    ),
]

P, IRC = "fwpub_abcdefgh12345678", "fwirc_abcdefgh12345678"
NOW = "2026-12-21T12:00:00Z"
RECEIPT = {
    "install_receipt_id": IRC,
    "path": "pub/x",
    "version": V,
    "byte_length": 1,
    "sha256": A,
    "observed_at": NOW,
    "attested_by": "service",
}
ROW = {
    "row": "item",
    "item_id": "a",
    "relative_path": "x",
    "intent": "create",
    "state": "verified",
    "reason": None,
    "retryable": False,
    "installed": True,
    "generation": 0,
    "offset": 0,
    "pending_change_id": None,
    "receipt": RECEIPT,
}
STAGE = {"publication_id": P, "manifest_sha256": D1}
ISSUE = {"item_id": "a", "issuance_id": "0123456789abcdef", "expected_generation": 0}
STATUS = {
    "publication_id": P,
    "manifest_sha256": D1,
    "state": "VERIFIED",
    "terminal": True,
    "cancel_requested": False,
    "revision": 4,
    "observed_at": NOW,
    "expires_at": None,
    "retained_until": NOW,
    "files": 1,
    "verified_bytes": 1,
    "item_counts": {"verified": 1},
    "parent_counts": {},
    "rows": [ROW],
    "next_cursor": None,
}
LIMITS = {
    "files": 256,
    "parents": 256,
    "manifest_bytes": 258048,
    "file_bytes": GIB10,
    "total_bytes": GIB10,
    "stage_items": 32,
    "stage_text_bytes": 122880,
    "ticket_ttl_seconds": 86400,
    "idle_expiry_seconds": 86400,
    "retention_seconds": 2592000,
}
BEGUN = {
    "publication_id": P,
    "manifest_sha256": D1,
    "schema_version": 1,
    "state": "OPEN",
    "replayed": False,
    "expires_at": NOW,
    "retained_until": None,
    "files": 1,
    "parents": 0,
    "total_bytes": 1,
    "effective_limits": LIMITS,
    "status_scope": "creator",
}
RESULT = {
    "index": 0,
    "item_id": "a",
    "disposition": "ISSUED",
    "generation": 1,
    "offset": 0,
    "ticket": {"url": "/files/v1/uploads/x", "token": "t", "expires_at": NOW},
}
STAGED = {"publication_id": P, "state": "OPEN", "results": [RESULT]}

UNDONE = ROW | {"reason": None, "receipt": None, "installed": False}


def w(name: str, schema: str, payload: Any, valid: bool, acs: str) -> dict[str, Any]:
    return {
        "id": f"wire-{name}",
        "ac": acs.split(),
        "schema": schema,
        "payload": payload,
        "valid": valid,
    }


def without(document: dict[str, Any], name: str) -> dict[str, Any]:
    return {key: value for key, value in document.items() if key != name}


wire = [
    w("begin-response", "begin.response", BEGUN, True, "AC-02 AC-03"),
    w(
        "begin-response-observer-scope",
        "begin.response",
        BEGUN | {"status_scope": "observer"},
        False,
        "AC-12",
    ),
    w("stage-text", "stage.request", STAGE | {"items": [ISSUE | {"text": ""}]}, True, "AC-01"),
    w(
        "stage-ticket",
        "stage.request",
        STAGE | {"items": [ISSUE | {"request_ticket": True}]},
        True,
        "AC-01",
    ),
    w(
        "stage-text-and-ticket",
        "stage.request",
        STAGE | {"items": [ISSUE | {"text": "", "request_ticket": True}]},
        False,
        "AC-02",
    ),
    w("stage-neither", "stage.request", STAGE | {"items": [ISSUE]}, False, "AC-02"),
    w(
        "stage-handle",
        "stage.request",
        STAGE | {"items": [ISSUE | {"source_file": {}}]},
        False,
        "AC-02 AC-12",
    ),
    w(
        "stage-remote-url",
        "stage.request",
        STAGE | {"items": [ISSUE | {"url": "x"}]},
        False,
        "AC-02",
    ),
    w(
        "stage-no-issuance-id",
        "stage.request",
        STAGE | {"items": [without(ISSUE, "issuance_id") | {"text": ""}]},
        False,
        "AC-02",
    ),
    w(
        "stage-32-items",
        "stage.request",
        STAGE | {"items": [ISSUE | {"item_id": f"i{n}", "text": ""} for n in range(32)]},
        True,
        "AC-03",
    ),
    w(
        "stage-33-items",
        "stage.request",
        STAGE | {"items": [ISSUE | {"item_id": f"i{n}", "text": ""} for n in range(33)]},
        False,
        "AC-03",
    ),
    w("stage-0-items", "stage.request", STAGE | {"items": []}, False, "AC-03"),
    w(
        "stage-ttl-299",
        "stage.request",
        STAGE | {"items": [ISSUE | {"request_ticket": True, "ttl_seconds": 299}]},
        False,
        "AC-03",
    ),
    w(
        "stage-ttl-300",
        "stage.request",
        STAGE | {"items": [ISSUE | {"request_ticket": True, "ttl_seconds": 300}]},
        True,
        "AC-03",
    ),
    w("stage-response-issued", "stage.response", STAGED, True, "AC-11"),
    w(
        "stage-response-issued-without-ticket",
        "stage.response",
        STAGED | {"results": [without(RESULT, "ticket")]},
        False,
        "AC-11",
    ),
    w(
        "stage-response-token-replayed",
        "stage.response",
        STAGED | {"results": [RESULT | {"disposition": "ALREADY_ISSUED"}]},
        False,
        "AC-11",
    ),
    w(
        "stage-response-token-with-superseded",
        "stage.response",
        STAGED | {"results": [RESULT | {"disposition": "SUPERSEDED"}]},
        False,
        "AC-11",
    ),
    w(
        "stage-response-cancelled",
        "stage.response",
        STAGED
        | {
            "state": "CANCELLED",
            "results": [
                {"index": 0, "item_id": "a", "disposition": "CANCELLED", "prior_stage": "STAGED"}
            ],
        },
        True,
        "AC-11",
    ),
    w(
        "stage-without-digest",
        "stage.request",
        without(STAGE, "manifest_sha256") | {"items": [ISSUE | {"text": ""}]},
        False,
        "AC-02",
    ),
    w(
        "stage-two-items-one-issuance-id",
        "stage.request",
        STAGE
        | {"items": [ISSUE | {"item_id": item, "request_ticket": True} for item in ("a", "b")]},
        True,
        "AC-01 AC-02",
    ),
    w(
        "stage-expected-generation-64",
        "stage.request",
        STAGE | {"items": [ISSUE | {"expected_generation": 64, "text": ""}]},
        True,
        "AC-03",
    ),
    w(
        "stage-expected-generation-65",
        "stage.request",
        STAGE | {"items": [ISSUE | {"expected_generation": 65, "text": ""}]},
        False,
        "AC-03",
    ),
    w("finalize", "finalize.request", STAGE, True, "AC-01"),
    w("finalize-without-digest", "finalize.request", {"publication_id": P}, False, "AC-02"),
    w("finalize-single-file-fields", "finalize.request", STAGE | {"length": 1}, False, "AC-12"),
    w(
        "finalize-response",
        "finalize.response",
        STAGE | {"state": "SEALED", "revision": 2, "joined": False},
        True,
        "AC-11",
    ),
    w("status", "status.request", {"publication_id": P}, True, "AC-11"),
    w("status-page-0", "status.request", {"publication_id": P, "page_size": 0}, False, "AC-03"),
    w("status-page-200", "status.request", {"publication_id": P, "page_size": 200}, True, "AC-03"),
    w("status-page-201", "status.request", {"publication_id": P, "page_size": 201}, False, "AC-03"),
    w("status-by-key", "status.request", {"request_key": KEY}, False, "AC-11"),
    w(
        "status-all-assigned",
        "status.request",
        {"publication_id": P, "assigned": True},
        False,
        "AC-12",
    ),
    w("status-verified", "status.response", STATUS, True, "AC-01 AC-11"),
    w(
        "status-verified-without-receipt",
        "status.response",
        STATUS | {"rows": [ROW | {"receipt": None}]},
        False,
        "AC-11",
    ),
    w(
        "status-pending-with-receipt",
        "status.response",
        STATUS | {"rows": [ROW | {"state": "pending_approval", "installed": False}]},
        False,
        "AC-11",
    ),
    w(
        "status-pending-claimed-installed",
        "status.response",
        STATUS | {"rows": [ROW | {"state": "pending_approval", "receipt": None}]},
        False,
        "AC-11",
    ),
    w(
        "status-refused-strategy",
        "status.response",
        STATUS
        | {
            "state": "FAILED",
            "rows": [
                ROW | {"state": "refused", "reason": STRATEGY, "receipt": None, "installed": False}
            ],
        },
        True,
        "AC-11",
    ),
    w(
        "status-refused-without-reason",
        "status.response",
        STATUS | {"state": "FAILED", "rows": [UNDONE | {"state": "refused"}]},
        False,
        "AC-11",
    ),
    w(
        "status-refused-but-uncertain",
        "status.response",
        STATUS | {"state": "PARTIAL", "rows": [UNDONE | {"state": "refused", "reason": LOST}]},
        False,
        "AC-11",
    ),
    w(
        "status-approval-expired",
        "status.response",
        STATUS | {"state": "FAILED", "rows": [UNDONE | {"state": "expired", "reason": LATE}]},
        True,
        "AC-11",
    ),
    w(
        "status-expired-for-another-reason",
        "status.response",
        STATUS | {"state": "FAILED", "rows": [UNDONE | {"state": "expired", "reason": STRATEGY}]},
        False,
        "AC-11",
    ),
    w(
        "status-refused-claimed-installed",
        "status.response",
        STATUS | {"rows": [ROW | {"state": "refused", "reason": STRATEGY, "receipt": None}]},
        False,
        "AC-11",
    ),
    w(
        "status-installed-unverified",
        "status.response",
        STATUS
        | {
            "state": "PARTIAL",
            "rows": [ROW | {"state": "applied_unverified", "reason": LOST, "receipt": None}],
        },
        True,
        "AC-11",
    ),
    w("status-response-token", "status.response", STATUS | {"token": "t"}, False, "AC-11"),
    w("cancel", "cancel.request", {"publication_id": P}, True, "AC-11"),
    w("cancel-force", "cancel.request", {"publication_id": P, "force": True}, False, "AC-02"),
    w("cancel-upload-id", "cancel.request", {"upload_id": "fwupl_abcdefgh"}, False, "AC-12"),
    w(
        "cancel-in-flight",
        "cancel.response",
        {
            "publication_id": P,
            "disposition": "CANCEL_REQUESTED",
            "reason": "APPLY_IN_FLIGHT",
            "changed": True,
            "state": "APPLYING",
            "item_counts": {"applying": 1},
            "parent_counts": {},
        },
        True,
        "AC-11",
    ),
    w(
        "error",
        "error",
        {"code": "conflict", "field": "request_key", "detail": "intent_conflict", "index": None},
        True,
        "AC-02",
    ),
    w(
        "error-echoing-a-value",
        "error",
        {
            "code": "conflict",
            "field": "request_key",
            "detail": "intent_conflict",
            "index": None,
            "value": KEY,
        },
        False,
        "AC-02",
    ),
]


def main() -> None:
    path = HERE / "vectors.json"
    document = {
        "contract_version": 1,
        "t0": T0,
        "inventory": inventory,
        "request_keys": request_keys,
        "settlement": settlement,
        "transitions": transitions,
        "wire": wire,
    }
    path.write_text(json.dumps(document, indent=1) + "\n", encoding="utf-8")
    ran = subprocess.run(  # noqa: S603 - a fixed command over this package's own files
        [
            "node",
            "--experimental-strip-types",
            "--no-warnings",
            str(HERE / "client.ts"),
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    answers = json.loads(ran.stdout)
    for vector in inventory:
        found = answers.get(vector["id"], {}).get("ok")
        if found is not None and "error" not in vector["expect"]:
            vector["expect"]["manifest_sha256"] = found["manifest_sha256"]
            vector["expect"]["canonical_bytes"] = found["canonical_bytes"]
    path.write_text(json.dumps(document, indent=1) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()

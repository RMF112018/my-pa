"""Write `schemas.json` and `contract.json`, the frozen machine-readable tables.

python -m tests.contract.files_publication.build_contract [--check]
"""

# ruff: noqa: ANN401, E501 - tables of literal JSON, one row to a line
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from my_pa.domain.files import publication as p
from my_pa.domain.files.publication_ledger import PublicationLimits

HERE = Path(__file__).parent
#: Owner decision 2026-12-22 (dependency 21): extremely liberal activation limits.
LIMITS = PublicationLimits()
OWNER = "owner 2026-12-22"
LIBERAL = "extremely liberal by owner decision; a ceiling against runaway use, not pacing"
END = r"(?![\s\S])"  # `$` admits a trailing newline in Python and not in JavaScript
SHA = {"type": "string", "pattern": f"^[0-9a-f]{{64}}{END}"}
VERSION = {"type": "string", "pattern": f"^fv1_[0-9a-f]{{64}}{END}"}
ITEM = {"type": "string", "pattern": f"^[A-Za-z0-9][A-Za-z0-9._-]{{0,63}}{END}"}
ISSUANCE = {"type": "string", "pattern": f"^[A-Za-z0-9_-]{{16,64}}{END}"}
PUBLICATION = {"type": "string", "pattern": f"^fwpub_[A-Za-z0-9]{{8,64}}{END}"}
WORKSPACE = {"type": "string", "pattern": f"^[a-z][a-z0-9_]{{0,63}}{END}"}
PATH = {"type": "string", "maxLength": 4096}
TIME = {"type": "string", "format": "date-time"}
COUNT = {"type": "integer", "minimum": 0}
BYTES = {"type": "integer", "minimum": 0, "maximum": p.MAX_TOTAL_BYTES}

STATES = [
    "OPEN",
    "SEALED",
    "APPLYING",
    "AWAITING_APPROVAL",
    "VERIFIED",
    "PARTIAL",
    "FAILED",
    "CANCELLED",
    "EXPIRED",
]
ITEM_STATES = [
    "declared",
    "receiving",
    "staged",
    "waiting_parent",
    "pending_approval",
    "applying",
    "applied_unverified",
    "verified",
    "retryable_error",
    "conflict",
    "denied",
    "cancelled",
    "expired",
    "indeterminate",
    "refused",
]
PARENT_OUTCOMES = [
    "waiting_parent",
    "pending",
    "reused",
    "created",
    "denied",
    "externally_changed",
    "indeterminate",
    "cancelled",
]
DISPOSITIONS = [
    "ISSUED",
    "ALREADY_ISSUED",
    "SUPERSEDED",
    "INTENT_CONFLICT",
    "TICKET_EXPIRED",
    "GENERATION_CONFLICT",
    "ROTATION_LIMIT",
    "UNKNOWN_ITEM",
    "STAGED",
    "DIGEST_MISMATCH",
    "REFUSED",
    "SEALED",
    "CANCEL_REQUESTED",
    "CANCELLED",
    "EXPIRED",
]
ITEM_REASONS = [
    "UNSUPPORTED_REPLACEMENT_STRATEGY",
    "EXTERNAL_CHANGE_DISPLACED",
    "INSTALLED_VERSION_UNVERIFIED",
    "UNVERIFIED",
    "version_conflict",
    "external_change_detected",
    "exists",
    "not_found",
    "unsupported_entry",
    "digest_mismatch",
    "quota",
    "denied",
    "approval_denied",
    "approval_expired",
    "parent_unsatisfied",
    "unavailable",
]
#: `refused` is a definitive refusal before any visible change, and says which.
REFUSED_REASONS = [
    "UNSUPPORTED_REPLACEMENT_STRATEGY",
    "unsupported_entry",
    "digest_mismatch",
    "quota",
    "denied",
]


def obj(properties: dict[str, Any], *optional: str, **extra: Any) -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": properties,
        "required": [name for name in properties if name not in optional],
        **extra,
    }


def ref(name: str) -> dict[str, str]:
    return {"$ref": f"#/$defs/{name}"}


def nullable(schema: dict[str, Any]) -> dict[str, Any]:
    return {"anyOf": [schema, {"type": "null"}]}


def _without(schema: dict[str, Any], *names: str) -> dict[str, Any]:
    kept = {name: value for name, value in schema["properties"].items() if name not in names}
    return {
        **schema,
        "properties": kept,
        "required": [name for name in schema["required"] if name not in names],
    }


def schemas() -> dict[str, Any]:
    """The payloads; an observer's page is the creator's without what serves to act on it."""
    found = _creators_schemas()
    defs = found["$defs"]
    listing = obj(
        {
            "cursor": defs["status.request"]["properties"]["cursor"],
            "page_size": defs["status.request"]["properties"]["page_size"],
        },
        "cursor",
        "page_size",
    )
    listed = obj(
        {
            "publication_id": PUBLICATION,
            "workspace_id": WORKSPACE,
            "state": {"enum": STATES},
            "terminal": {"type": "boolean"},
            "began_at": TIME,
            "files": COUNT,
        }
    )
    page = _without(defs["status.response"], "manifest_sha256")
    page["properties"]["rows"] = {**page["properties"]["rows"], "items": ref("monitor.row")}
    defs["monitor.request"] = {"oneOf": [listing, ref("status.request")]}
    defs["monitor.row"] = {
        "oneOf": [
            _without(row, "pending_change_id", "generation", "offset", "retryable")
            for row in defs["status.row"]["oneOf"]
        ]
    }
    defs["monitor.response"] = {
        "oneOf": [
            obj(
                {
                    "observed_at": TIME,
                    "publications": {"type": "array", "items": listed, "maxItems": 200},
                    "next_cursor": defs["status.response"]["properties"]["next_cursor"],
                }
            ),
            page,
        ]
    }
    return found


def _creators_schemas() -> dict[str, Any]:
    entry = {
        "item_id": ITEM,
        "relative_path": {**PATH, "minLength": 1},
        "byte_length": BYTES,
        "sha256": SHA,
    }
    stage_common = {
        "item_id": ITEM,
        "issuance_id": ISSUANCE,
        "expected_generation": {"type": "integer", "minimum": 0, "maximum": p.MAX_GENERATIONS},
    }
    counts = {"type": "object", "additionalProperties": COUNT}
    limits = {
        "files": COUNT,
        "parents": COUNT,
        "manifest_bytes": COUNT,
        "file_bytes": COUNT,
        "total_bytes": COUNT,
        "stage_items": COUNT,
        "stage_text_bytes": COUNT,
        "ticket_ttl_seconds": COUNT,
        "idle_expiry_seconds": COUNT,
        "retention_seconds": COUNT,
    }
    receipt = obj(
        {
            "install_receipt_id": {"type": "string", "pattern": f"^fwirc_[A-Za-z0-9]{{8,64}}{END}"},
            "path": PATH,
            "version": VERSION,
            "byte_length": BYTES,
            "sha256": SHA,
            "observed_at": TIME,
            "attested_by": {"const": "service"},
        }
    )
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "urn:my-pa:files-publication:1",
        "title": "files.publication.* v1 payloads",
        "$defs": {
            "entry": {
                "oneOf": [
                    obj({**entry, "intent": {"const": "create"}}),
                    obj({**entry, "intent": {"const": "replace"}, "expected_version": VERSION}),
                ]
            },
            "begin.request": obj(
                {
                    "workspace_id": WORKSPACE,
                    "destination_root": PATH,
                    "schema_version": {"const": 1},
                    "request_key": {
                        "type": "string",
                        "pattern": f"^fpk1_[0-9]{{10}}_[0-9a-f]{{32}}{END}",
                    },
                    "entries": {
                        "type": "array",
                        "items": ref("entry"),
                        "minItems": 1,
                        "maxItems": p.MAX_FILES,
                    },
                    "monitoring_required": {"type": "boolean"},
                },
                "monitoring_required",
            ),
            "begin.response": obj(
                {
                    "publication_id": PUBLICATION,
                    "manifest_sha256": SHA,
                    "schema_version": {"const": 1},
                    "state": {"enum": STATES},
                    "replayed": {"type": "boolean"},
                    "expires_at": nullable(TIME),
                    "retained_until": nullable(TIME),
                    "files": COUNT,
                    "parents": COUNT,
                    "total_bytes": BYTES,
                    "effective_limits": obj(limits),
                    "status_scope": {"enum": ["creator", "creator_and_observers"]},
                }
            ),
            "stage.request": obj(
                {
                    "publication_id": PUBLICATION,
                    "manifest_sha256": SHA,
                    "items": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": p.MAX_STAGE_ITEMS,
                        "items": {
                            "oneOf": [
                                obj({**stage_common, "text": {"type": "string"}}),
                                obj(
                                    {
                                        **stage_common,
                                        "request_ticket": {"const": True},
                                        "ttl_seconds": {
                                            "type": "integer",
                                            "minimum": 300,
                                            "maximum": 86400,
                                        },
                                    },
                                    "ttl_seconds",
                                ),
                            ]
                        },
                    },
                }
            ),
            "stage.result": obj(
                {
                    "index": COUNT,
                    "item_id": ITEM,
                    "disposition": {"enum": DISPOSITIONS},
                    "generation": COUNT,
                    "issued_generation": COUNT,
                    "offset": BYTES,
                    "item_state": {"enum": ITEM_STATES},
                    "prior_stage": nullable({"enum": ["DECLARED", "RECEIVING", "STAGED"]}),
                    "reason": {"enum": ITEM_REASONS},
                    "citation_warning": {},
                    "ticket": obj(
                        {"url": {"type": "string"}, "token": {"type": "string"}, "expires_at": TIME}
                    ),
                },
                "generation",
                "issued_generation",
                "offset",
                "item_state",
                "prior_stage",
                "reason",
                "citation_warning",
                "ticket",
                # The bearer appears exactly once: with ISSUED, and with nothing else.
                **{
                    "if": {"properties": {"disposition": {"const": "ISSUED"}}},
                    "then": {"required": ["ticket", "generation", "offset"]},
                    "else": {"not": {"required": ["ticket"]}},
                },
            ),
            "stage.response": obj(
                {
                    "publication_id": PUBLICATION,
                    "state": {"enum": STATES},
                    "results": {
                        "type": "array",
                        "items": ref("stage.result"),
                        "minItems": 1,
                        "maxItems": p.MAX_STAGE_ITEMS,
                    },
                }
            ),
            "finalize.request": obj({"publication_id": PUBLICATION, "manifest_sha256": SHA}),
            "finalize.response": obj(
                {
                    "publication_id": PUBLICATION,
                    "manifest_sha256": SHA,
                    "state": {"enum": STATES},
                    "revision": COUNT,
                    "joined": {"type": "boolean"},
                    # WP6: what the citation check of the staged prose warned of.
                    "citation_warnings": {
                        "type": "array",
                        "minItems": 1,
                        "items": obj({"item_id": ITEM, "citation_warning": {"type": "object"}}),
                    },
                },
                "citation_warnings",
            ),
            "status.request": obj(
                {
                    "publication_id": PUBLICATION,
                    "cursor": {"type": "string", "minLength": 1, "maxLength": 512},
                    "page_size": {"type": "integer", "minimum": 1, "maximum": 200},
                    "states": {
                        "type": "array",
                        "minItems": 1,
                        "uniqueItems": True,
                        "items": {"enum": sorted({*ITEM_STATES, *PARENT_OUTCOMES})},
                    },
                },
                "cursor",
                "page_size",
                "states",
            ),
            "receipt": receipt,
            "status.row": {
                "oneOf": [
                    obj(
                        {
                            "row": {"const": "parent"},
                            "parent_id": {
                                "type": "string",
                                "pattern": f"^fwpar_[A-Za-z0-9]{{8,64}}{END}",
                            },
                            "relative_path": PATH,
                            "outcome": {"enum": PARENT_OUTCOMES},
                            "dependents": COUNT,
                            "pending_change_id": nullable({"type": "string"}),
                        }
                    ),
                    obj(
                        {
                            "row": {"const": "item"},
                            "item_id": ITEM,
                            "relative_path": PATH,
                            "intent": {"enum": ["create", "replace"]},
                            "state": {"enum": ITEM_STATES},
                            "reason": nullable({"enum": ITEM_REASONS}),
                            "retryable": {"type": "boolean"},
                            "installed": {"type": "boolean"},
                            "generation": COUNT,
                            "offset": BYTES,
                            "pending_change_id": nullable({"type": "string"}),
                            "receipt": nullable(ref("receipt")),
                        },
                        allOf=[
                            {
                                "if": {"properties": {"state": {"const": "verified"}}},
                                "then": {
                                    "properties": {
                                        "receipt": ref("receipt"),
                                        "installed": {"const": True},
                                    }
                                },
                                "else": {"properties": {"receipt": {"type": "null"}}},
                            },
                            {
                                "if": {"properties": {"state": {"const": "refused"}}},
                                "then": {"properties": {"reason": {"enum": REFUSED_REASONS}}},
                            },
                            {
                                "if": {"properties": {"state": {"const": "expired"}}},
                                "then": {
                                    "properties": {
                                        "reason": nullable({"const": "approval_expired"}),
                                    }
                                },
                            },
                            {
                                "if": {
                                    "properties": {
                                        "state": {
                                            "enum": [
                                                s
                                                for s in ITEM_STATES
                                                if s
                                                not in (
                                                    "verified",
                                                    "applied_unverified",
                                                    "indeterminate",
                                                )
                                            ]
                                        }
                                    }
                                },
                                "then": {"properties": {"installed": {"const": False}}},
                            },
                        ],
                    ),
                ]
            },
            "status.response": obj(
                {
                    "publication_id": PUBLICATION,
                    "manifest_sha256": SHA,
                    "state": {"enum": STATES},
                    "terminal": {"type": "boolean"},
                    "cancel_requested": {"type": "boolean"},
                    "revision": COUNT,
                    "observed_at": TIME,
                    "expires_at": nullable(TIME),
                    "retained_until": nullable(TIME),
                    "files": COUNT,
                    "verified_bytes": BYTES,
                    "item_counts": counts,
                    "parent_counts": counts,
                    "rows": {"type": "array", "items": ref("status.row"), "maxItems": 200},
                    "next_cursor": nullable({"type": "string", "maxLength": 512}),
                }
            ),
            "cancel.request": obj({"publication_id": PUBLICATION}),
            "cancel.response": obj(
                {
                    "publication_id": PUBLICATION,
                    "disposition": {
                        "enum": [
                            "CANCELLED",
                            "CANCEL_REQUESTED",
                            "VERIFIED",
                            "PARTIAL",
                            "FAILED",
                            "EXPIRED",
                        ]
                    },
                    "reason": nullable({"const": "APPLY_IN_FLIGHT"}),
                    "changed": {"type": "boolean"},
                    "state": {"enum": STATES},
                    "item_counts": counts,
                    "parent_counts": counts,
                }
            ),
            "error": obj(
                {
                    "code": {
                        "enum": [
                            "invalid_request",
                            "denied",
                            "unavailable",
                            "unsupported",
                            "not_found",
                            "conflict",
                            "rate_limited",
                            "internal_error",
                        ]
                    },
                    "field": {"type": "string"},
                    "detail": {"enum": sorted(ERRORS)},
                    "index": nullable(COUNT),
                }
            ),
        },
    }


#: detail -> (public error code, operations, meaning). The public code decides retry
#: guidance through `contracts.v1.errors.retry_guidance_for`; none is added.
ERRORS: dict[str, tuple[str, str, str]] = {
    "type": ("invalid_request", "all", "wrong JSON type"),
    "unknown_field": ("invalid_request", "all", "a member this schema does not name"),
    "missing_field": ("invalid_request", "all", "a required member is absent"),
    "unexpected_field": ("invalid_request", "begin", "expected_version on a create, null included"),
    "invalid_value": ("invalid_request", "all", "a member breaks its pattern or bounds"),
    "unsupported_schema_version": ("invalid_request", "begin", "schema_version is not 1"),
    "empty_manifest": ("invalid_request", "begin", "no entries"),
    "duplicate_item_id": ("invalid_request", "begin, stage", "an id repeats in the list"),
    "duplicate_path": ("invalid_request", "begin", "two entries name one path"),
    "path_collision": ("invalid_request", "begin", "a file is also a parent of another entry"),
    "invalid_path": ("invalid_request", "begin", "files-workspace contract section 3"),
    "noncanonical_name": ("invalid_request", "begin", "not NFC, unassigned, or a trailing slash"),
    "too_large": ("invalid_request", "begin, stage", "a count or byte bound is exceeded"),
    "too_many_parents": ("invalid_request", "begin", "more than 256 distinct parents"),
    "total_too_large": ("invalid_request", "begin", "declared bytes exceed the batch total"),
    "manifest_too_large": ("invalid_request", "begin", "canonical manifest exceeds its bound"),
    "request_key_in_future": ("invalid_request", "begin", "beyond the clock tolerance"),
    "expired_intent": ("conflict", "begin, status", "first use too old, or retention is over"),
    "intent_conflict": ("conflict", "begin, stage, finalize", "key or digest binds other content"),
    "stages_incomplete": ("conflict", "finalize", "an item has no verified staged bytes"),
    "version_conflict": ("conflict", "begin", "the replaced version is not current"),
    "exists": ("conflict", "begin", "a create names an existing entry"),
    "unsupported_replacement_strategy": (
        "unsupported",
        "begin",
        "a replace, for which no mount is qualified; or a create the mount cannot make exclusive",
    ),
    "unsupported_mount_profile": ("unsupported", "begin", "name semantics are not qualified"),
    "unsupported_transport": ("unsupported", "stage", "a byte source this workspace cannot stage"),
    "workspace_read_only": ("unsupported", "all writes", "the workspace takes no write"),
    "quota": ("unavailable", "begin, stage", "space, live batches, streams or decisions"),
    "invalid_cursor": ("invalid_request", "status", "not this publication, filter or page size"),
    "cursor_expired": ("conflict", "status", "pinned over five minutes; restart without it"),
    "not_found": ("not_found", "all", "unknown, another creator's, or not visible: one answer"),
    "no_observer": (
        "unsupported",
        "begin",
        "monitoring_required, and no assigned client could watch it now",
    ),
    "denied": ("denied", "all", "grant or standing refuses"),
}


def contract() -> dict[str, Any]:
    new = "chosen here"
    return {
        "contract": "files.publication.*",
        "contract_version": 1,
        "status": "specified; no operation is registered, composed, granted or served",
        "operations": {
            name: {
                "effect": effect,
                "proposed_purpose": purpose,
                "additional_authority": extra,
                "replay_scope": scope,
                "remote_key": key,
            }
            for name, effect, purpose, extra, scope, key in [
                (
                    "files.publication.begin",
                    "write",
                    "file_publication_authoring",
                    "workspace admission; underlying authority per intent rechecked at apply",
                    "principal + client + workspace + request_key",
                    "caller's request_key; never replaced by the server's fresh idempotency key",
                ),
                (
                    "files.publication.stage",
                    "write",
                    "file_publication_authoring",
                    "files.write_text for text; files.upload.begin and .finalize for tickets",
                    "creator + workspace + publication + item + issuance_id",
                    "caller's issuance_id",
                ),
                (
                    "files.publication.finalize",
                    "write, destructive when any item replaces",
                    "file_publication_authoring",
                    "files.mkdir for each created parent; the item's own write",
                    "publication",
                    "none; publication_id and digest are the identity",
                ),
                (
                    "files.publication.status",
                    "read",
                    "file_publication_read",
                    "current workspace read standing, rechecked per page",
                    "none",
                    "none",
                ),
                (
                    "files.publication.monitor",
                    "read",
                    "file_publication_read",
                    "files.stat, and the operator's assignment now and at begin, rechecked per page",
                    "none",
                    "none",
                ),
                (
                    "files.publication.cancel",
                    "write",
                    "file_publication_authoring",
                    "none; it can only fence owned work",
                    "publication",
                    "none",
                ),
            ]
        },
        "identifiers": {
            "publication_id": "fwpub_ + 8-64 alphanumerics; IdKind allocation deferred",
            "parent_id": "fwpar_ + 8-64 alphanumerics; IdKind allocation deferred",
            "install_receipt_id": "fwirc_ + 8-64 alphanumerics; IdKind allocation deferred",
            "item_id": "caller; ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$; unique in the manifest",
            "issuance_id": "caller; ^[A-Za-z0-9_-]{16,64}$; fresh per attempt to obtain a ticket",
            "request_key": "caller; fpk1_<10-digit Unix seconds>_<128 random bits, lower hex>",
        },
        "canonicalization": {
            "form": "RFC 8785 UTF-8 JSON, SHA-256, lower hex",
            "members": ["destination_root", "entries", "schema_version", "workspace_id"],
            "entry_members": [
                "byte_length",
                "expected_version (replace only)",
                "intent",
                "item_id",
                "relative_path",
                "sha256",
            ],
            "order": "entries by item_id, ASCII byte order",
            "omitted": ["request_key", "issuance ids", "tokens", "timestamps", "transport"],
            "names": "NFC and assigned in the server's Unicode version; refused, never normalized",
            "file_bytes": "never altered",
        },
        "limits": {
            name: {"value": value, "source": source, "rationale": why}
            for name, value, source, why in [
                ("files", p.MAX_FILES, "R01", "proposed starting limit"),
                ("parents", p.MAX_PARENTS, "R02.6", "proposed starting limit"),
                (
                    "manifest_bytes",
                    p.MAX_MANIFEST_BYTES,
                    "adopted by the coordinator; R01 proposed 262144",
                    "largest bound whose worst ensure_ascii request, plus 4096 bytes of framing, "
                    "fits MAX_REQUEST_BYTES 762288; 262092 bytes escape to 765149",
                ),
                ("file_bytes", p.MAX_TOTAL_BYTES, "R01", "the workspace's own bound may be lower"),
                ("total_bytes", p.MAX_TOTAL_BYTES, "R01", "or quota, staging, preimage budget"),
                (
                    "item_id_characters",
                    p.MAX_ITEM_ID_CHARACTERS,
                    new,
                    "256 ids add at most 16 KiB; a safe log and row key",
                ),
                ("stage_items", p.MAX_STAGE_ITEMS, "R01", "proposed starting limit"),
                (
                    "stage_text_bytes",
                    p.MAX_STAGE_TEXT_BYTES,
                    "R01",
                    "all inline texts together; six-fold escaping still fits the envelope",
                ),
                (
                    "stage_metadata_bytes",
                    p.MAX_STAGE_METADATA_BYTES,
                    "R01",
                    "unreachable: 32 bounded items encode to at most 6240 bytes",
                ),
                (
                    "generations_per_item",
                    p.MAX_GENERATIONS,
                    new,
                    "adopted by the coordinator; bounds issuance rows at 16384 per publication; "
                    "counts fresh tickets only, never a replay",
                ),
                (
                    "key_future_tolerance_seconds",
                    p.KEY_FUTURE_TOLERANCE_SECONDS,
                    new,
                    "ordinary clock skew; far below the 24 h window",
                ),
                (
                    "key_first_admission_seconds",
                    p.KEY_FIRST_ADMISSION_SECONDS,
                    "R02.2",
                    "exactly 24 h is admitted, one second more is not",
                ),
                (
                    "retention_seconds",
                    p.RECEIPT_RETENTION_SECONDS,
                    "R01, R02.2",
                    "from settlement; exactly 30 days still replays",
                ),
                (
                    "cursor_ttl_seconds",
                    p.CURSOR_TTL_SECONDS,
                    "R02.9",
                    "from the first page; terminal pages do not expire within retention",
                ),
                ("idle_expiry_seconds", 86400, "R01", "from the last staging progress; OPEN only"),
                ("page_size", 200, new, "the files plane's PAGE_SIZE; default and maximum"),
                ("live_batches_per_client_workspace", LIMITS.live_per_client, OWNER, LIBERAL),
                ("active_streams_per_batch", 32, OWNER, LIBERAL),
                ("live_batches_global", LIMITS.live_global, OWNER, LIBERAL),
                ("outstanding_decisions_per_client", LIMITS.decisions_per_client, OWNER, LIBERAL),
                ("outstanding_decisions_global", LIMITS.decisions_global, OWNER, LIBERAL),
            ]
        },
        "precedence": {
            "begin": [
                "envelope shape and unknown fields",
                "schema_version",
                "workspace_id syntax",
                "destination_root syntax",
                "request_key syntax",
                "entry count",
                "each entry in input order",
                "duplicate item_id",
                "duplicate path",
                "file/directory collision",
                "parent count",
                "total bytes",
                "manifest bytes",
                "authorization and workspace admission",
                "retained key: replay or intent_conflict",
                "key in future",
                "key expired",
                "root, mount profile and strategy preflight",
                "placement and expected versions",
                "capacity reservation",
                "admit",
            ],
            "stage_envelope": [
                "shape",
                "missing issuance_id",
                "duplicate item_id",
                "text and metadata bounds",
                "authorization",
                "publication visibility",
                "manifest_sha256",
            ],
            "stage_item": [
                "CANCELLED or EXPIRED with prior_stage",
                "CANCEL_REQUESTED",
                "SEALED",
                "INTENT_CONFLICT for an issuance_id this item used with other fields",
                "STAGED",
                "SUPERSEDED",
                "TICKET_EXPIRED",
                "ALREADY_ISSUED",
                "GENERATION_CONFLICT",
                "ROTATION_LIMIT",
                "ISSUED, STAGED, DIGEST_MISMATCH or REFUSED",
            ],
            "settlement": [
                "any pending decision or item: nonterminal, AWAITING_APPROVAL if a decision waits",
                "any indeterminate or INSTALLED_VERSION_UNVERIFIED: PARTIAL",
                "every file verified: VERIFIED",
                "any file installed or parent created: PARTIAL",
                "publication cancelled or expired: CANCELLED or EXPIRED",
                "otherwise: FAILED",
            ],
        },
        "transitions": {
            "OPEN": ["SEALED", "CANCELLED", "EXPIRED"],
            "SEALED": ["APPLYING", "AWAITING_APPROVAL", "CANCELLED"],
            "APPLYING": ["AWAITING_APPROVAL", "VERIFIED", "PARTIAL", "FAILED", "CANCELLED"],
            "AWAITING_APPROVAL": ["APPLYING", "VERIFIED", "PARTIAL", "FAILED", "CANCELLED"],
            "VERIFIED": [],
            "PARTIAL": [],
            "FAILED": [],
            "CANCELLED": [],
            "EXPIRED": [],
        },
        "item_states": ITEM_STATES,
        "parent_outcomes": PARENT_OUTCOMES,
        "receipt_observation": {
            "meaning": "the entry was observed once at observed_at; not a historical locator",
            "reader_check": "files.stat, then preview or download that version and hash it",
            "files.stat version differs": "stale",
            "files.stat not_found": "unavailable",
            "access withdrawn": "the ordinary nondisclosing refusal",
        },
        "errors": {
            detail: {"code": code, "operations": operations, "meaning": meaning}
            for detail, (code, operations, meaning) in ERRORS.items()
        },
        # `SafeDetail` members a registration would add; checked against the live enum.
        "errors_delta": [
            "cursor_expired",
            "denied",
            "duplicate_item_id",
            "duplicate_path",
            "empty_manifest",
            "expired_intent",
            "intent_conflict",
            "invalid_cursor",
            "invalid_value",
            "manifest_too_large",
            "missing_field",
            "noncanonical_name",
            "path_collision",
            "request_key_in_future",
            "stages_incomplete",
            "too_many_parents",
            "total_too_large",
            "unexpected_field",
            "unknown_field",
            "unsupported_mount_profile",
            "unsupported_replacement_strategy",
            "unsupported_schema_version",
            "unsupported_transport",
        ],
        # The 17 `files.*` MCP tool definitions at 5ca3547e, computed from that tree.
        "baseline_files_tools_sha256": "14063de7d3eab8459a525e30c9debc9b8892bb160ee3549d475cd86437600545",
        "strategies": {
            "replace": p.ReplacementStrategy.PRESERVE_BY_LINK.value,
            "create": p.ReplacementStrategy.CREATE_EXCLUSIVE.value,
            "carried_by": [
                "item intent",
                "pending approval binding",
                "worker job",
                "attempt journal",
                "store invocation",
            ],
            "origin": "recorded in the staged object itself, apart from the strategy fields; an "
            "object and a record that disagree are refused before displacement",
            "replace_install": "hard-link the observed file into history, exchange the staged "
            "object into the name in one call, examine what came out; another writer's object "
            "is kept and the item is a conflict (EXTERNAL_CHANGE_DISPLACED), never put back; it "
            "is its own history version only if it is a file with no other name, and is "
            "otherwise reported by kind (directory, or other: a symlink, FIFO, socket or "
            "device); a volume without the exchange moves the old object out and then the new "
            "one in, by renames that never overwrite, and puts the old one back if it stops in "
            "between; one without hard links or either rename refuses before the target is "
            "named (owner decisions 2026-12-22 and 2026-12-26)",
            "create_install": "exclusive link or exclusive rename, else refused",
            "observation": "the attempt's held object at the full target path; otherwise "
            "INSTALLED_VERSION_UNVERIFIED and no version",
        },
        "mode_transport": [
            {"mode": mode, "transport": transport, "status": status, "note": note}
            for mode, transport, status, note in [
                ("direct", "inline_text", "specified", "needs WP2, WP3 and WP4"),
                (
                    "direct",
                    "http_ticket",
                    "specified",
                    "needs a staging-only ticket; today's completing PATCH installs the file",
                ),
                (
                    "direct",
                    "source_file_handle",
                    "unqualified",
                    "refused unsupported_transport until staged-only ingestion is qualified",
                ),
                (
                    "approval",
                    "inline_text",
                    "specified",
                    "needs WP2, WP3 and WP5; no pending change before seal",
                ),
                (
                    "approval",
                    "http_ticket",
                    "specified",
                    "needs WP2, WP3 and WP5; today's finalize creates the pending change",
                ),
                ("approval", "source_file_handle", "unqualified", "as direct"),
                ("read_only", "any", "unsupported", "workspace_read_only"),
                ("any", "arbitrary_remote_url", "unsupported", "excluded by R01"),
                (
                    "any",
                    "files_upload_ticket",
                    "unsupported",
                    "a single-file ticket never joins a publication",
                ),
                (
                    "any",
                    "operator_group_approval",
                    "unsupported",
                    "one decision per mutation; grouping needs its own binding",
                ),
            ]
        ],
        "deferred": [],
    }


def render() -> dict[str, str]:
    return {
        name: json.dumps(document, indent=1, ensure_ascii=False) + "\n"
        for name, document in (("schemas.json", schemas()), ("contract.json", contract()))
    }


if __name__ == "__main__":
    stale = []
    for name, text in render().items():
        path = HERE / name
        if "--check" in sys.argv:
            if not path.exists() or path.read_text(encoding="utf-8") != text:
                stale.append(name)
        else:
            path.write_text(text, encoding="utf-8")
    sys.exit(f"stale: {stale}" if stale else 0)

"""Compact ChatLLM façade tools published on the existing `/mcp` resource.

Presentation only. Canonical capability names remain the dispatch and
authorization key. This module does not own grants, OAuth, or `invoke`.
Nested canonical `arguments` are carried whole to `normalize` then
`ApplicationService.invoke`; this façade does not bind, dispatch, or execute
tools.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Final, Literal

from mcp.types import Tool, ToolAnnotations

from my_pa.adapters.mcp.tools import TOOLS
from my_pa.adapters.remote_request import remote_tool_schema
from my_pa.application.errors import InvalidRequestError, SafeDetail, UnsupportedError
from my_pa.domain.identity.chatllm_capability_policy import chatllm_feature_override
from my_pa.domain.identity.operation import Capability, is_destructive_capability, is_operator_only

__all__ = [
    "DESCRIBE_TOOL",
    "FACADE_TOOL_NAMES",
    "OPERATOR_TOOL",
    "PROFILE_VERSION",
    "READ_TOOL",
    "WRITE_TOOL",
    "compact_tools",
    "facade_kind",
    "facade_tool_names",
    "prepare_compact_call",
    "render_describe",
]

PROFILE_VERSION: Final = "chatllm-gateway-v1"
DESCRIBE_TOOL: Final = "my_pa.describe"
READ_TOOL: Final = "my_pa.read"
WRITE_TOOL: Final = "my_pa.write"
OPERATOR_TOOL: Final = "my_pa.operator"
#: The four façade tool names; any other name a compact client may call is a
#: canonical top-level tool (files-workspace contract section 17.4).
FACADE_TOOL_NAMES: Final = frozenset({DESCRIBE_TOOL, READ_TOOL, WRITE_TOOL, OPERATOR_TOOL})

_KINDS: Final = frozenset({"read", "write", "operator"})
_DEFAULT_LIMIT: Final = 25
_MAX_LIMIT: Final = 100
_MAX_QUERY: Final = 200

_FEATURE_BY_FAMILY: Final[Mapping[str, str]] = {
    "capabilities": "system",
    "sources": "sources",
    "knowledge": "knowledge",
    "capture": "capture",
    "review": "review",
    "continuity": "continuity",
    "tasks": "work",
    "commitments": "work",
    "documents": "documents",
    "context": "context",
    "entities": "people",
    "relationship_memory": "people",
    "reports": "reports",
    "goodnotes": "goodnotes",
    "constraints": "constraints",
    "constraint_categories": "constraints",
    "constraint_external_refs": "constraints",
    "constraint_signals": "constraints",
    "project_controls": "constraints",
    "meetings": "meetings",
    # WP-RMNT-1: the reMarkable notebook transcription names.
    "notebooks": "meetings",
    # WP-SUS-2: the standup update pack, its signals and their review.
    "standup_signals": "meetings",
    "record_events": "record_events",
    # Record lineage S1 (contract section 7); `meetings.notes.*` stays `meetings`.
    "issues": "lineage",
    "records": "lineage",
    # Record lineage S4 (contract section 7): the 2 Program reads. The v2
    # Commitment reads stay `work` and `reports.manifest` stays `reports`.
    "programs": "programs",
    # CPM Workbench S5b-2 (contract section 3.13.3): the 7 Schedule names.
    "schedule_series": "schedule",
    "schedule_publications": "schedule",
    "schedule_activities": "schedule",
    "schedule_changes": "schedule",
    # Schedule Scenarios S6-3 (contract section 15.12.3): the 5 plane families;
    # `schedule_series.current` and `.match_decisions` are `schedule_series`.
    "schedule_scenarios": "schedule",
    "schedule_scenario_versions": "schedule",
    "schedule_cpm_runs": "schedule",
    "schedule_scenario_outputs": "schedule",
    "schedule_baselines": "schedule",
    # P6 XER import S7-4a (contract section 10.1): the 5 P6 families;
    # `schedule_publications.import_p6` is `schedule_publications`.
    "schedule_p6_fields": "schedule",
    "schedule_p6_activities": "schedule",
    "schedule_p6_relationships": "schedule",
    "schedule_p6_calendars": "schedule",
    "schedule_p6_field_values": "schedule",
    # Files workspace (files-workspace contract section 12): the 17 `files.*` names.
    "files": "files",
    # Communications intelligence WP4-S5 (contract section 16): the 3 reads.
    "communications": "communications",
    # Project-report reads WP4P-S4 (design section 2.9): the 5 reads.
    "project_reports": "project_reports",
    # WP-PDI-3: the eight Project Document Intelligence reads.
    "project_documents": "project_documents",
}

_WRAPPER_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "capability": {"type": "string", "minLength": 1},
        "arguments": {"type": "object"},
    },
    "required": ["capability", "arguments"],
    "additionalProperties": False,
}

_DESCRIBE_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "feature": {"type": "string", "minLength": 1},
        "kind": {"type": "string", "enum": sorted(_KINDS)},
        "query": {"type": "string", "minLength": 1, "maxLength": _MAX_QUERY},
        "capability": {"type": "string", "minLength": 1},
        "cursor": {"type": "string", "minLength": 1},
        "limit": {"type": "integer", "minimum": 1, "maximum": _MAX_LIMIT},
    },
    "additionalProperties": False,
}

_CANONICAL_TOOLS: Final[Mapping[str, Tool]] = {tool.name: tool for tool in TOOLS}


def facade_kind(capability: Capability) -> Literal["read", "write", "operator"]:
    """Remote-profile kind for one canonical capability."""
    from my_pa.adapters.mcp.remote import is_remote_write

    if is_operator_only(capability):
        return "operator"
    if is_remote_write(capability):
        return "write"
    return "read"


def feature_label(capability_name: str) -> str:
    """Presentation family for an eligible canonical name. Never a grant.

    The domain's ChatLLM policy may relabel a name its family would mislabel
    (WP-CITE: `records.cite` is no lineage capability); the transport itself
    names none.
    """
    try:
        overridden = chatllm_feature_override(Capability(capability_name))
    except ValueError:
        overridden = None
    if overridden is not None:
        return overridden
    family = capability_name.split(".", 1)[0]
    return _FEATURE_BY_FAMILY.get(family, "other")


def facade_tool_names(allowed_canonical: frozenset[str]) -> frozenset[str]:
    """Façade names published for this request's eligible canonical set."""
    if not allowed_canonical:
        return frozenset()
    names = {DESCRIBE_TOOL}
    for raw in allowed_canonical:
        try:
            capability = Capability(raw)
        except ValueError:
            continue
        kind = facade_kind(capability)
        if kind == "read":
            names.add(READ_TOOL)
        elif kind == "write":
            names.add(WRITE_TOOL)
        else:
            names.add(OPERATOR_TOOL)
    return frozenset(names)


def compact_tools(allowed_tools: frozenset[str]) -> tuple[Tool, ...]:
    """Façade Tool objects for the names this request may list."""
    catalog = (
        Tool(
            name=DESCRIBE_TOOL,
            description="Filtered catalog and contract lookup for currently eligible capabilities.",
            input_schema=_DESCRIBE_SCHEMA,
            annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
        ),
        Tool(
            name=READ_TOOL,
            description="Invoke one currently eligible non-write, non-operator capability.",
            input_schema=_WRAPPER_SCHEMA,
            annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
        ),
        Tool(
            name=WRITE_TOOL,
            description="Invoke one currently eligible write, non-operator capability.",
            input_schema=_WRAPPER_SCHEMA,
            annotations=ToolAnnotations(read_only_hint=False, open_world_hint=False),
        ),
        Tool(
            name=OPERATOR_TOOL,
            description="Invoke one currently eligible operator-only capability.",
            input_schema=_WRAPPER_SCHEMA,
            annotations=ToolAnnotations(read_only_hint=False, open_world_hint=False),
        ),
    )
    return tuple(tool for tool in catalog if tool.name in allowed_tools)


def _as_object(value: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise InvalidRequestError()
    return value


#: Files-workspace contract section 17.4: the one surrounding pair a model may
#: wrap a capability name in, and the ASCII whitespace around it.
_QUOTE_PAIRS: Final = frozenset(
    {('"', '"'), ("'", "'"), ("`", "`"), ("\u201c", "\u201d"), ("\u2018", "\u2019")}
)
_ASCII_SPACE: Final = " \t\n\r\f\v"


def _unquoted(name: str) -> str | None:
    """`name` without surrounding ASCII whitespace and one quote pair, if that changes it."""
    stripped = name.strip(_ASCII_SPACE)
    if len(stripped) >= 2 and (stripped[0], stripped[-1]) in _QUOTE_PAIRS:
        stripped = stripped[1:-1].strip(_ASCII_SPACE)
    return stripped if stripped and stripped != name else None


def _unsupported_name(
    name: str,
    allowed_canonical: frozenset[str],
    kind: Literal["read", "write", "operator"] | None,
) -> UnsupportedError:
    """The refusal for a name outside the eligible set: a hint only for a quoted eligible one.

    Never executes anything. The hint (`capability_name_has_quotes`) is given
    only when the unquoted name is eligible here and of `kind` (any kind for
    describe); otherwise the refusal is the unchanged bare `unsupported`, so
    no ungranted or uncomposed name is confirmed.
    """
    candidate = _unquoted(name)
    if candidate is not None and candidate in allowed_canonical:
        try:
            capability = Capability(candidate)
        except ValueError:
            return UnsupportedError()
        if kind is None or facade_kind(capability) == kind:
            return UnsupportedError(SafeDetail.CAPABILITY_NAME_HAS_QUOTES)
    return UnsupportedError()


def _parse_wrapper(document: Mapping[str, Any]) -> tuple[str, Mapping[str, Any]]:
    extra = set(document) - {"capability", "arguments"}
    if extra:
        raise InvalidRequestError(SafeDetail.NAME)
    raw_name = document.get("capability")
    nested = document.get("arguments")
    if not isinstance(raw_name, str) or not raw_name.strip():
        raise InvalidRequestError(SafeDetail.NAME)
    if not isinstance(nested, Mapping):
        raise InvalidRequestError(SafeDetail.PAYLOAD)
    return raw_name, nested


def prepare_compact_call(
    tool_name: str,
    document: Mapping[str, Any] | None,
    *,
    allowed_canonical: frozenset[str],
) -> tuple[str, Mapping[str, Any] | None]:
    """Return the canonical tool name and arguments, or describe sentinels.

    Describe is signalled by returning `DESCRIBE_TOOL` as the name. Execution
    names are canonical capability values. Raises application errors for
    wrapper/kind/eligibility failures before `invoke`.
    """
    document = _as_object(document)
    if tool_name == DESCRIBE_TOOL:
        extra = set(document) - set(_DESCRIBE_SCHEMA["properties"])
        if extra:
            raise InvalidRequestError()
        return DESCRIBE_TOOL, document
    if tool_name not in {READ_TOOL, WRITE_TOOL, OPERATOR_TOOL}:
        raise UnsupportedError()
    target_name, nested = _parse_wrapper(document)
    expected: Literal["read", "write", "operator"] = (
        "read" if tool_name == READ_TOOL else "write" if tool_name == WRITE_TOOL else "operator"
    )
    if target_name not in allowed_canonical:
        raise _unsupported_name(target_name, allowed_canonical, expected)
    try:
        capability = Capability(target_name)
    except ValueError:
        raise UnsupportedError() from None
    if facade_kind(capability) != expected:
        raise InvalidRequestError()
    return target_name, nested


def _catalog_item(name: str) -> dict[str, Any]:
    tool = _CANONICAL_TOOLS.get(name)
    try:
        capability = Capability(name)
    except ValueError:
        raise UnsupportedError() from None
    summary = tool.description if tool is not None else None
    return {
        "capability": name,
        "kind": facade_kind(capability),
        "feature": feature_label(name),
        "summary": summary,
        "destructive": is_destructive_capability(capability),
        "idempotent": bool(tool.annotations.idempotent_hint)
        if tool is not None and tool.annotations is not None
        else False,
    }


def render_describe(
    document: Mapping[str, Any] | None, *, allowed_canonical: frozenset[str]
) -> str:
    """JSON catalog or contract lookup, already filtered by `allowed_canonical`."""
    document = _as_object(document)
    extra = set(document) - set(_DESCRIBE_SCHEMA["properties"])
    if extra:
        raise InvalidRequestError()
    feature = document.get("feature")
    kind = document.get("kind")
    query = document.get("query")
    exact = document.get("capability")
    cursor = document.get("cursor")
    limit = document.get("limit", _DEFAULT_LIMIT)
    if feature is not None and (not isinstance(feature, str) or not feature):
        raise InvalidRequestError()
    if kind is not None and kind not in _KINDS:
        raise InvalidRequestError()
    if query is not None and (not isinstance(query, str) or not (1 <= len(query) <= _MAX_QUERY)):
        raise InvalidRequestError(SafeDetail.QUERY)
    if exact is not None and (not isinstance(exact, str) or not exact):
        raise InvalidRequestError(SafeDetail.NAME)
    if cursor is not None and (not isinstance(cursor, str) or not cursor):
        raise InvalidRequestError(SafeDetail.CURSOR)
    if not isinstance(limit, int) or isinstance(limit, bool) or not (1 <= limit <= _MAX_LIMIT):
        raise InvalidRequestError(SafeDetail.LIMIT)

    if exact is not None:
        if exact not in allowed_canonical:
            raise _unsupported_name(exact, allowed_canonical, None)
        item = _catalog_item(exact)
        tool = _CANONICAL_TOOLS.get(exact)
        schema = None if tool is None else remote_tool_schema(tool.input_schema)
        result = {
            "profile": PROFILE_VERSION,
            "item": item,
            "input_schema": schema,
            "annotations": None
            if tool is None or tool.annotations is None
            else tool.annotations.model_dump(exclude_none=True),
        }
        return json.dumps(result, separators=(",", ":"))

    rows = [_catalog_item(name) for name in allowed_canonical]
    if feature is not None:
        rows = [row for row in rows if row["feature"] == feature]
    if kind is not None:
        rows = [row for row in rows if row["kind"] == kind]
    if query is not None:
        needle = query.casefold()
        rows = [
            row
            for row in rows
            if needle in str(row["capability"]).casefold()
            or needle in str(row["feature"]).casefold()
            or needle in str(row["summary"] or "").casefold()
        ]
    rows.sort(key=lambda row: (str(row["feature"]), str(row["capability"])))
    if cursor is not None:
        start = next(
            (index + 1 for index, row in enumerate(rows) if str(row["capability"]) == cursor),
            None,
        )
        rows = [] if start is None else rows[start:]
    page = rows[:limit]
    next_cursor = None
    if len(rows) > limit:
        next_cursor = str(page[-1]["capability"]) if page else None
    return json.dumps(
        {"profile": PROFILE_VERSION, "items": page, "next_cursor": next_cursor},
        separators=(",", ":"),
    )

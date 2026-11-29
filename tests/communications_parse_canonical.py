"""A canonical, content-preserving serialization of one `parse_publication` answer.

Used by the parser v1-against-v2 equality proof
(`tests/unit/test_communications_parser_v2_equality.py`): every field of the
answer -- status, rejection, every diagnostic entry and code count, every
record outcome and normalized message, every mailbox item -- is rendered into
plain JSON values and digested. `exclude` names dataclass fields left out (the
v2 `signals` attribute, which v1 does not have). Synthetic fixtures only.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from collections.abc import Collection, Mapping
from datetime import date, datetime
from enum import Enum

__all__ = ["canonical", "digest"]


def canonical(value: object, exclude: Collection[str] = ()) -> object:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            f.name: canonical(getattr(value, f.name), exclude)
            for f in dataclasses.fields(value)
            if f.name not in exclude
        }
    if isinstance(value, Enum):
        return f"{type(value).__name__}.{value.value}"
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(k): canonical(v, exclude) for k, v in sorted(value.items())}
    if isinstance(value, tuple | list):
        return [canonical(v, exclude) for v in value]
    if isinstance(value, frozenset | set):
        return sorted(json.dumps(canonical(v, exclude), sort_keys=True) for v in value)
    return value


def digest(value: object, exclude: Collection[str] = ()) -> str:
    rendered = json.dumps(canonical(value, exclude), sort_keys=True, ensure_ascii=True)
    return hashlib.sha256(rendered.encode()).hexdigest()

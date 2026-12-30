"""MPI-DDEP 07: the reader's evidence, and what a refresh is compared with, as bytes."""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping
from dataclasses import asdict
from datetime import datetime
from typing import Any, Final

from my_pa.application.joint_research import Enumeration, Evidence, Window
from my_pa.application.joint_research_bridge import Earlier
from my_pa.domain.meeting.prep_sources import SourceReceipt

__all__ = ["earlier_bytes", "evidence_bytes", "read_earlier", "read_evidence", "record_bytes",
           "record_of"]  # fmt: skip

EVIDENCE: Final = "prep-research-evidence-v1"
EARLIER: Final = "prep-research-earlier-v1"


def record_bytes(record: Mapping[str, Any]) -> bytes:
    def plain(value: object) -> str:
        if isinstance(value, datetime):
            return value.isoformat()
        raise TypeError(type(value).__name__)

    said = json.dumps(record, sort_keys=True, ensure_ascii=False, default=plain)
    return said.encode()


def record_of(data: bytes, schema: str) -> dict[str, Any]:
    found = json.loads(data)
    if not isinstance(found, dict) or found.get("schema") != schema:
        raise ValueError(f"not a record of {schema}")
    return found


def evidence_bytes(evidence: Evidence) -> bytes:
    return record_bytes({"schema": EVIDENCE, "evidence": _evidence_record(evidence)})


def read_evidence(data: bytes) -> Evidence:
    return _evidence(record_of(data, EVIDENCE)["evidence"])


def earlier_bytes(earlier: Earlier) -> bytes:
    return record_bytes(
        {
            "schema": EARLIER,
            "evidence": _evidence_record(earlier.evidence),
            "cutoff": earlier.cutoff,
            "submitted": base64.b64encode(earlier.submitted).decode(),
            "reports": list(earlier.reports),
        }
    )


def read_earlier(data: bytes) -> Earlier:
    said = record_of(data, EARLIER)
    return Earlier(
        _evidence(said["evidence"]),
        datetime.fromisoformat(said["cutoff"]),
        base64.b64decode(said["submitted"]),
        tuple(said["reports"]),
    )


def _evidence_record(evidence: Evidence) -> dict[str, Any]:
    return {
        "request_sha256": evidence.request_sha256,
        "receipts": [asdict(one) for one in evidence.receipts],
        "enumerations": [
            {**asdict(one), "window": None if one.window is None else list(one.window)}
            for one in evidence.enumerations
        ],
    }


def _at(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


def _window(said: list[str | None] | None) -> Window | None:
    if said is None:
        return None
    start, end = said
    if end is None:
        raise ValueError("a window has an end")
    return Window(_at(start), datetime.fromisoformat(end))


def _evidence(said: Mapping[str, Any]) -> Evidence:
    receipts = tuple(
        SourceReceipt(
            **{
                **one,
                "available_at": _at(one["available_at"]),
                "effective_at": _at(one["effective_at"]),
                "observed_at": _at(one["observed_at"]),
                "places": tuple((place, sha) for place, sha in one["places"]),
            }
        )
        for one in said["receipts"]
    )
    listings = tuple(
        Enumeration(
            **{
                **one,
                "sources": tuple(one["sources"]),
                "unavailable": tuple(one["unavailable"]),
                "observed_at": _at(one["observed_at"]),
                "window": _window(one["window"]),
            }
        )
        for one in said["enumerations"]
    )
    return Evidence(said["request_sha256"], receipts, listings)

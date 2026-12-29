"""MPI-DDEP 07: the SCI side's own form of the research receipts, before the one shared rule.

Taken over once from the verified SCI return R02 (`sci_cor_contract_R02.py`, SHA-256
`cd292294490776f69adfd9a43c58f7181e9bef1b2f454d5515a6b68b1487c507`): its mapping of the SCI
records onto `research-receipts-v1`, and nothing that decides. Authorization, windows and
times are judged in `research_receipts` alone, for both pipelines.

The mapping copies each value from its own source: the asked window from the assignment, the
stated one from the lane report and the read one from the reader's trace. In the SCI return the
two assignments could differ from each other, so that each check could be shown alone. In the
service both must be those of the frozen plan: `bound_to` says whether they are.

An empty answer grants nothing. `research_admission` binds the reader, the trace, the policy and
the controller to what is stored.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final

from my_pa.application.research_receipts import authorization_faults, coverage_faults

__all__ = ["ALL_HISTORY", "SCHEMA", "bound_to", "evaluate"]

SCHEMA: Final = "sci-research-receipt-admission-r02"
ALL_HISTORY: Final = "all dates; no limit back in time"
_CELL: Final = ("topic_id", "lane", "scope_id")
_NOT_AUTHORIZED: Final = ("authorization_not_complete",)
_NOT_COVERED: Final = ("receipt_not_complete",)


def _cell(record: Mapping[str, Any]) -> dict[str, Any]:
    return {name: record[name] for name in _CELL}


def _asked(assignment: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "request_id": assignment["link"]["request_id"],
        "attempt_id": assignment["attempt_id"],
        **_cell(assignment),
        "window_start": assignment["search_window_start"],
        "all_dates": assignment["history_rule"] == ALL_HISTORY,
        "cutoff_at": assignment["cutoff_at"],
    }


def _added(assignment: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "request_id": assignment["link"]["request_id"],
        "request_revision": assignment["link"]["request_revision"],
        "attempt_id": assignment["attempt_id"],
        "plan_sha256": assignment["link"]["plan_pin"]["sha256"],
        **_cell(assignment),
        "project_id": assignment["scope"]["subject_id"],
        "window_start": assignment["search_window_start"],
        "cutoff_at": assignment["cutoff_at"],
        "source_ids": assignment["receipt_source_ids"],
        "added_topics": assignment["added_topics_count"],
    }


def _sources(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [
        {"source_id": row["record_id"], "version": row["version"], "sha256": row["content_sha256"]}
        for row in rows
    ]


def _stated(
    report: Mapping[str, Any] | None, assignment: Mapping[str, Any]
) -> dict[str, Any] | None:
    if report is None:
        return None
    if (report["schema"], report["kind"]) != ("shared-research-v1", "lane_report"):
        raise ValueError("no lane report of this contract")
    if (report["lane"], report["attempt_id"], report["link"]["request_id"]) != (
        assignment["lane"],
        assignment["attempt_id"],
        assignment["link"]["request_id"],
    ):
        raise ValueError("another lane report")
    cell = (assignment["topic_id"], assignment["scope_id"])
    (row,) = (one for one in report["coverage"] if (one["topic_id"], one["scope_id"]) == cell)
    sources = {one["source_ref_id"]: one for one in report["sources"]}
    refs = row["source_ref_ids"]
    if len(sources) != len(report["sources"]) or len(set(refs)) != len(refs):
        raise ValueError("a source reference twice")
    chosen = [sources[ref] for ref in refs]
    if any(one["scope_id"] != assignment["scope_id"] for one in chosen):
        raise ValueError("a source of another scope")
    return {
        "coverage_start_at": row["coverage_start_at"],
        "coverage_end_at": row["coverage_end_at"],
        "sources": _sources(chosen),
    }


def _read(trace: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if trace is None:
        return None
    return {
        "schema": trace["schema"],
        "request_id": trace["link"]["request_id"],
        "attempt_id": trace["attempt_id"],
        **_cell(trace),
        "reader": trace["reader"],
        "basis": trace["basis"],
        "read_from": trace["read_from"],
        "all_dates": trace["all_history"],
        "read_end": trace["read_end"],
        "started_at": trace["started_at"],
        "finished_at": trace["finished_at"],
        "trace_sha256": trace["trace_pin"]["sha256"],
        "terminal": trace["terminal"],
        "sources": _sources(trace["sources"]),
    }


def evaluate(envelope: object) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The faults of the authorization and of the coverage, as the shared rule gives them."""
    if not isinstance(envelope, Mapping) or envelope.get("schema") != SCHEMA:
        return _NOT_AUTHORIZED, _NOT_COVERED
    try:
        workers = envelope["workers"]
        if not isinstance(workers, (list, tuple)) or not all(
            isinstance(name, str) and name for name in workers
        ):
            return _NOT_AUTHORIZED, _NOT_COVERED
        read = _read(envelope["independent_read"])
    except (KeyError, TypeError, AttributeError, ValueError):
        return _NOT_AUTHORIZED, _NOT_COVERED
    try:
        authorization = authorization_faults(
            envelope["controller_authorization"],
            _added(envelope["extension_assignment"]),
            envelope["controller_policy"],
            policy_sha256=envelope["policy_pin"]["sha256"],
            workers=workers,
            first_read_at=None if read is None else read["started_at"],
        )
    except (KeyError, TypeError, AttributeError, ValueError):
        authorization = _NOT_AUTHORIZED
    try:
        assignment = envelope["coverage_assignment"]
        coverage = coverage_faults(
            _asked(assignment),
            _stated(envelope["lane_report"], assignment),
            read,
            workers=workers,
        )
    except (KeyError, TypeError, AttributeError, ValueError):
        coverage = _NOT_COVERED
    return authorization, coverage


def bound_to(
    envelope: Mapping[str, Any], asked: Mapping[str, Any], added: Mapping[str, Any] | None
) -> bool:
    """Whether both assignments are the plan's own. `asked` and `added` are in the form of the
    shared rule and were made from the frozen plan; `added` is `None` for a cell of the request.
    """
    try:
        if _asked(envelope["coverage_assignment"]) != dict(asked):
            return False
        return added is None or _added(envelope["extension_assignment"]) == dict(added)
    except (KeyError, TypeError, AttributeError):
        return False

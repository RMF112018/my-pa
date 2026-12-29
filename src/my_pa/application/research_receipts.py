"""One rule for added topics, time windows and read receipts: `research-receipts-v1`.

COR/NCS R02 (F2, F5). Shared by the Meeting's prep (MPI) and the daily briefing (SCI): plain
records in, closed codes out, nothing but the standard library, so that both load this very
file and neither has a copy of the rule. The frozen SRR-V1 records keep their form; what is
here stands beside them.

**A topic that is added is authorized before anybody reads for it.** The controller issues one
record for each cell (topic, lane, scope): bound to the request, the attempt, the plan as it
was, the sources, the window and the cutoff, and to the policy that lets the controller do so.
The owner approves the policy once, with its limits; within them no topic needs the owner. A
remark such as "scope unchanged" is no such record, a worker is no controller, and a record
made after the reading began authorizes nothing.

**A window is read exactly.** Asked, stated and read are three things. The read one comes from
the reader that opened the sources, with the moments at which it began and ended and the digest
of its trace. What a plan says is never put in its place. Less than asked is not enough; more
needs an authorization of its own first.

**A moment has an offset.** `Z` and `+00:00` are the same; without an offset, and with `-00:00`,
which says that the zone is not known, there is no moment.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Final

__all__ = [
    "AUTHORIZATION",
    "POLICY",
    "READ",
    "RULE",
    "authorization_faults",
    "coverage_faults",
    "instant",
]

RULE: Final = "research-receipts-v1"
AUTHORIZATION: Final = "research-extension-authorization-v1"
POLICY: Final = "research-extension-policy-v1"
READ: Final = "research-read-receipt-v1"

_INSTANT: Final = re.compile(
    r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)"
)
_SHA: Final = re.compile(r"[0-9a-f]{64}")
_CELL: Final = ("topic_id", "lane", "scope_id")


def instant(value: object) -> datetime:
    """The moment in UTC, or `ValueError`: RFC 3339 with an offset that is known."""
    if not isinstance(value, str) or _INSTANT.fullmatch(value) is None or value.endswith("-00:00"):
        raise ValueError("a moment has its date, its time and its offset")
    return datetime.fromisoformat(value).astimezone(UTC)


def authorization_faults(
    given: Mapping[str, Any] | None,
    cell: Mapping[str, Any],
    policy: Mapping[str, Any] | None,
    *,
    policy_sha256: str | None,
    workers: Collection[str],
    first_read_at: str | None,
) -> tuple[str, ...]:
    """Why this added cell may not count. Empty: it was authorized before it was read.

    `cell`: `request_id`, `request_revision`, `attempt_id`, `plan_sha256`, `topic_id`, `lane`,
    `scope_id`, `project_id`, `window_start` (`None`: all dates), `cutoff_at`, `source_ids` (what
    was read) and `added_topics`, how many the plan has in all.
    """
    if given is None or policy is None:
        return ("authorization_not_established",)
    try:
        return tuple(_authorization(given, cell, policy, policy_sha256, workers, first_read_at))
    except (KeyError, TypeError, AttributeError):
        return ("authorization_not_complete",)
    except ValueError:
        return ("not_a_moment",)


def _authorization(
    given: Mapping[str, Any],
    cell: Mapping[str, Any],
    policy: Mapping[str, Any],
    policy_sha256: str | None,
    workers: Collection[str],
    first_read_at: str | None,
) -> list[str]:
    if given["schema"] != AUTHORIZATION or policy["schema"] != POLICY:
        return ["authorization_not_complete"]
    faults = [
        f"authorization_of_another_{name}"
        for name in ("request_id", "request_revision", "attempt_id", "plan_sha256", *_CELL,
                     "project_id")
        if given[name] != cell[name]
    ]  # fmt: skip
    if instant(given["cutoff_at"]) != instant(cell["cutoff_at"]):
        faults.append("authorization_of_another_cutoff")
    if _start(given["window_start"]) != _start(cell["window_start"]):
        faults.append("authorization_of_another_window")
    named = (policy["policy_id"], policy["revision"], policy_sha256)
    if (given["policy_id"], given["policy_revision"], given["policy_sha256"]) != named:
        faults.append("authorization_under_another_policy")
    if not policy["owner_approval_ref"]:
        faults.append("policy_not_approved")
    approver = given["approved_by"]
    if approver in workers:
        faults.append("approved_by_a_worker")
    elif approver not in policy["controllers"]:
        faults.append("approved_by_no_controller")
    if (
        cell["lane"] not in policy["lanes"]
        or cell["scope_id"] not in policy["scope_ids"]
        or cell["project_id"] not in policy["project_ids"]
        or not set(given["source_categories"]) <= set(policy["source_categories"])
        or not given["source_categories"]
        or cell["added_topics"] > policy["max_added_topics"]
        or _wider(_start(cell["window_start"]), _start(policy["earliest_window_start"]))
    ):
        faults.append("outside_the_policy")
    if not set(cell["source_ids"]) <= set(given["source_ids"]):
        faults.append("source_not_authorized")
    approved = instant(given["approved_at"])
    if approved < instant(policy["owner_approved_at"]):
        faults.append("approved_before_the_policy")
    if first_read_at is None:
        faults.append("no_read_receipt")
    elif approved >= instant(first_read_at):
        faults.append("authorized_after_the_reading_began")
    return faults


def _start(value: str | None) -> datetime | None:
    return None if value is None else instant(value)


def _wider(start: datetime | None, limit: datetime | None) -> bool:
    """Whether a window from `start` goes further back than `limit`; `None` is without end."""
    return limit is not None and (start is None or start < limit)


def coverage_faults(
    asked: Mapping[str, Any],
    stated: Mapping[str, Any] | None,
    read: Mapping[str, Any] | None,
    *,
    workers: Collection[str],
) -> tuple[str, ...]:
    """What is wrong between the asked, the stated and the read window of one cell.

    `asked`: `request_id`, `attempt_id`, the cell, `window_start`, `all_dates`, `cutoff_at`.
    `stated`: `coverage_start_at`, `coverage_end_at`, `sources`. `read`: a `READ` record.
    """
    try:
        return tuple(dict.fromkeys(_coverage(asked, stated, read, workers)))
    except (KeyError, TypeError, AttributeError):
        return ("receipt_not_complete",)
    except ValueError:
        return ("not_a_moment",)


def _coverage(
    asked: Mapping[str, Any],
    stated: Mapping[str, Any] | None,
    read: Mapping[str, Any] | None,
    workers: Collection[str],
) -> list[str]:
    end, start = instant(asked["cutoff_at"]), _start(asked["window_start"])
    if (start is None) is not (asked["all_dates"] is True) or (start is not None and start >= end):
        return ["no_valid_window_asked"]
    faults = []
    if stated is None:
        faults.append("no_row")
    else:
        said = _start(stated["coverage_start_at"])
        if said != start:
            faults.append("no_coverage_start" if said is None else "another_coverage_start")
        if instant(stated["coverage_end_at"]) != end:
            faults.append("another_coverage_end")
    if read is None:
        return [*faults, "no_read_receipt"]
    if read["schema"] != READ:
        return [*faults, "receipt_not_complete"]
    if any(read[name] != asked[name] for name in ("request_id", "attempt_id", *_CELL)):
        return [*faults, "receipt_of_another_cell"]
    if read["basis"] != "observed" or not _SHA.fullmatch(read["trace_sha256"] or ""):
        # A start that was copied from the plan, or that nobody knows, was not observed.
        return [*faults, "read_not_observed"]
    if not read["reader"] or read["reader"] in workers:
        return [*faults, "read_not_independent"]
    faults += _read_window(start, end, read)
    if read["terminal"] is not True:
        faults.append("not_read_to_the_end")
    if stated is not None:
        faults += _sources(stated["sources"], read["sources"])
    return faults


def _read_window(start: datetime | None, end: datetime, read: Mapping[str, Any]) -> list[str]:
    faults = []
    since, until = _start(read["read_from"]), instant(read["read_end"])
    began, ended = instant(read["started_at"]), instant(read["finished_at"])
    if (since is None) is not (read["all_dates"] is True):
        return ["read_not_observed"]  # it does not say from when
    if _wider(since, start) or until > end:
        faults.append("read_beyond_the_window")
    if (since is not None and (start is None or since > start)) or until < end:
        faults.append("window_not_read")
    if ended < began:
        faults.append("impossible_times")
    if ended < end:
        faults.append("window_not_read")  # what came until the cutoff was not there yet
    return faults


def _sources(said: Sequence[Mapping[str, Any]], read: Sequence[Mapping[str, Any]]) -> list[str]:
    def keys(rows: Sequence[Mapping[str, Any]]) -> set[tuple[str, str, str]]:
        return {(row["source_id"], row["version"], row["sha256"]) for row in rows}

    mine, true = keys(said), keys(read)
    if mine == true:
        return []
    names, others = {key[0] for key in mine - true}, {key[0] for key in true - mine}
    faults = ["another_source_version"] if names & others else []
    faults += ["source_not_read"] if names - others else []
    return faults + (["source_left_out"] if others - names else [])

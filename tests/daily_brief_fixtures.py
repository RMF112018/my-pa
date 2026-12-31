"""One fictional full day for the daily report's tests. No project, person or number is real."""

from __future__ import annotations

import hashlib
from dataclasses import asdict
from datetime import date, datetime, timedelta
from typing import Any, Final

from my_pa.domain.reports.daily_brief import (
    LANES,
    FileRef,
    Preflight,
    RegisterRef,
    ReportRef,
    canonical,
    day_times,
    manifest_document,
    ready_document,
)
from my_pa.domain.reports.daily_brief_markdown import PROJECTION_SCHEMA
from my_pa.domain.reports.daily_brief_notebook import TOPICS
from my_pa.domain.reports.daily_qualification import (
    AMENDMENT_SHA256,
    HEADS,
    OVERLAY_SHA256,
    RECORD_NAME,
    RECORD_SCHEMA,
    ordinary,
)

__all__ = ["DAY", "LIMITS", "RUN", "day_files", "file_ref", "limited_record", "projection"]

RUN: Final = "20270209-R06-FICTIONAL"
LIMITS: Final = ("The mail review is not complete.",)

#: A Tuesday with nothing closed.
DAY: Final = date(2027, 2, 9)

_SNAPSHOT: Final = "Harbor workbook, dated Feb. 5, 2027."


def _entry(placement: str, title: str, text: str, reference: str = _SNAPSHOT) -> dict[str, Any]:
    return {
        "type": "entry",
        "placements": [placement],
        "title": title,
        "text": text,
        "reference": reference,
    }


def _dashboard() -> list[dict[str, Any]]:
    return [
        {"type": "text", "text": "Dated evidence only; nothing here certifies today's status."},
        {
            "type": "metrics",
            "title": "Buyout status",
            "placements": ["metric-buyout"],
            "items": [
                {"value": "72.500%", "label": "Modeled coverage", "basis": "Feb. 5 workbook"},
                {"value": "18.0%", "label": "Recorded execution", "basis": "Feb. 5 workbook"},
                {"value": "15", "label": "Review topics", "basis": "Feb. 4 review"},
            ],
        },
        {
            "type": "chart",
            "kind": "horizontal-bar",
            "title": "Buyout target and model",
            "unit": "% of mapped budget",
            "category": "Measure",
            "series": ["Share"],
            "rows": [["Target", "80"], ["Model forecast", "72.5"], ["Recorded execution", "18.0"]],
        },
        {"type": "source", "text": f"{_SNAPSHOT} A forecast is not approved work."},
        {
            "type": "chart",
            "kind": "stacked-bar",
            "title": "Review outcomes",
            "unit": "topics",
            "category": "Review",
            "series": ["Addressed", "Partial", "Deferred", "Unverified"],
            "rows": [["Feb. 4 review", "8", "4", "1", "2"]],
        },
        {"type": "source", "text": "Review record of Feb. 4; coverage of a topic is not approval."},
        {
            "type": "callout",
            "kind": "decision",
            "title": "Decision gate",
            "lines": ["Confirm the controlling scope basis before release."],
        },
    ]


def _controls() -> list[dict[str, Any]]:
    core = [
        [
            f"Core measure {n} | scope {n % 3}",
            f"{n * 1234.5:,.2f}",
            "Unknown" if n % 5 == 0 else f"{n}",
            "Feb. 5",
        ]
        for n in range(1, 14)
    ]
    return [
        {
            "type": "metrics",
            "title": "Field records",
            "items": [
                {
                    "value": str(200 + n),
                    "label": f"Record view {n}",
                    "basis": "Feb. 5; +1 since Feb. 1",
                }
                for n in range(6)
            ]
            + [{"value": "Unknown", "label": "Prime change net", "basis": "Four drafts pending"}],
        },
        {
            "type": "chart",
            "kind": "line",
            "title": "Open records",
            "unit": "records",
            "category": "Date",
            "series": ["Open"],
            "rows": [["Jan. 6", "231"], ["Jan. 29", "239"], ["Feb. 5", "240"]],
        },
        {"type": "source", "text": "Three dated exports; filter rules unknown."},
        {
            "type": "chart",
            "kind": "range-bar",
            "title": "Reported duration",
            "unit": "months",
            "category": "Bidder",
            "series": ["Low", "High"],
            "rows": [["Bidder A", "34", "36.5"], ["Bidder B", "31", "31"]],
        },
        {"type": "heading", "text": "All 13 core measures", "level": 3},
        {
            "type": "table",
            "placements": [f"core-{n}" for n in range(1, 14)],
            "headers": ["Measure", "Value", "Change", "As of"],
            "rows": core,
            "right": ["Value"],
        },
    ]


def _actions() -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = [
        {
            "type": "chart",
            "kind": "stacked-bar",
            "title": "Actions by status",
            "unit": "actions",
            "category": "Register",
            "series": ["In progress", "Waiting", "Closed"],
            "rows": [["Feb. 5 register", "20", "15", "1"]],
        }
    ]
    blocks += [
        _entry(
            f"action-HB-{n:03}",
            f"HB-{n:03} | Action {n}",
            f"Confirm fictional item {n} with its owner before release; the date is not set. "
            "The earlier routing stands and no new owner is assigned.",
            f"Harbor register, version 4, line {n}.",
        )
        for n in range(1, 37)
    ]
    return blocks


def _correspondence() -> list[dict[str, Any]]:
    return [
        {"type": "text", "text": "The mail review is not complete."},
        {"type": "heading", "text": "Replies You Owe", "level": 3},
        {
            "type": "text",
            "text": "None is verified; the review is incomplete, so this is not an all-clear.",
        },
        {"type": "heading", "text": "Actions You Owe", "level": 3},
        {
            "type": "list",
            "items": ["Return the harbor mockup comments [asked Feb. 4].", "Sign < 3 forms."],
        },
        {"type": "heading", "text": "Uncertain", "level": 3},
        *(
            _entry(
                f"owed-{n}", f"Thread {n}: fictional subject", f"Possible reply {n}; not verified."
            )
            for n in range(1, 21)
        ),
    ]


def _opening() -> dict[str, list[dict[str, Any]]]:
    """Three of the register's actions on page 1, two on page 2."""

    def table(numbers: tuple[int, ...]) -> dict[str, Any]:
        return {
            "type": "table",
            "headers": ["No.", "What is needed", "When", "Detail"],
            "rows": [
                [str(n), f"Confirm item {n}", "Due today", "Action register"] for n in numbers
            ],
            "row_items": [f"HB-{n:03}" for n in numbers],
        }

    return {
        "My day": [
            {"type": "text", "text": "Not complete: the mail review is not finished."},
            {"type": "heading", "text": "My actions and decisions", "level": 3},
            table((1, 2, 3)),
        ],
        "Team and issues requiring intervention": [
            {"type": "heading", "text": "What the team owes", "level": 3},
            table((4, 5)),
        ],
    }


def projection(day: date = DAY) -> dict[str, Any]:
    sections = _opening() | {
        "Executive dashboard": _dashboard(),
        "Executive briefing": [
            _entry(f"priority-{n}", f"Priority {n}", f"What changed and why it matters, item {n}.")
            for n in range(1, 9)
        ],
        "Harbor controls": _controls(),
        "Action register": _actions(),
        "Supporting evidence": [
            _entry(f"finding-{n}", f"Finding {n}", f"Qualified detail {n}. " * 12)
            for n in range(1, 41)
        ],
        "Correspondence follow-up": _correspondence(),
    }
    said = ("3 today", "None found; check not complete", "2 today", "None today")
    return {
        "schema": PROJECTION_SCHEMA,
        "operating_date": day.isoformat(),
        "topics": [
            {"title": title, "summary": summary, "section": section}
            for (title, section), summary in zip(TOPICS.items(), said, strict=True)
        ],
        "sections": [{"title": name, "blocks": blocks} for name, blocks in sections.items()],
    }


# --- the producer's side of one fictional day ----------------------------------------------


def file_ref(root: str, name: str, data: bytes) -> FileRef:
    return FileRef(f"{root}/{name}", len(data), hashlib.sha256(data).hexdigest())


def research(root: str) -> dict[str, dict[str, Any]]:
    return {
        lane: {
            "status": "COMPLETE",
            "receipt": asdict(file_ref(root, f"RUNS/{RUN}/{lane}.json", lane.encode())),
        }
        for lane in LANES
    }


#: Stand-in for the synthesis's own receipt.
SYNTHESIS: Final = b"synthesis"


def limited_record(
    limitations: tuple[str, ...],
    day: date = DAY,
    cutoff: datetime | None = None,
    **change: Any,  # noqa: ANN401
) -> bytes:
    """The private file that a limited day needs, as far as the worker reads it."""
    lane = {"complete": True, "usable": True}
    return canonical(
        {
            "schema": RECORD_SCHEMA,
            "use": "The same day's executive briefing producer, and nobody else.",
            "disposition": "QUALIFIED_WITH_LIMITATIONS",
            "ordinary": ordinary({}, synthesis_eligible=False),
            "policy": {"overlay_sha256": OVERLAY_SHA256, "amendment_sha256": AMENDMENT_SHA256},
            "operating_date": day.isoformat(),
            "run_id": RUN,
            "limitations": list(limitations),
            "lanes": dict.fromkeys(LANES, lane),
            "cutoff_at": (cutoff or day_times(day).cutoff).isoformat(),
            "decided_at": day_times(day).cutoff.isoformat(),
            "synthesis": {"receipt": {"sha256": hashlib.sha256(SYNTHESIS).hexdigest()}},
            "heads": [{"name": name} for name in HEADS],
            "included": [{"id": "HB-001"}],
            "useful_because": "It names today's actions.",
            "shared_flag_refused": False,
            "case_sha256": "0" * 64,
        }
        | {
            name: []
            for name in ("control", "sources", "meetings", "carried", "metrics", "arrival_unknown")
        }
        | {name: {} for name in ("prior", "recordings", "excluded")}
        | change
    )


def day_files(
    root: str,
    *,
    report: ReportRef,
    action_register: RegisterRef,
    pulse_register: RegisterRef,
    preflight: Preflight,
    projection_bytes: bytes,
    placed: int,
    day: date = DAY,
    ready_at: datetime | None = None,
    limitations: tuple[str, ...] = LIMITS,
    cutoff: datetime | None = None,
) -> tuple[bytes, bytes, dict[str, Any]]:
    """READY, the manifest, and the manifest as a document."""
    manifest = manifest_document(
        day,
        run_id=RUN,
        lanes=research(root),
        synthesis=file_ref(root, f"RUNS/{RUN}/SYNTHESIS.json", SYNTHESIS),
        projection=file_ref(root, f"RUNS/{RUN}/PROJECTION.json", projection_bytes),
        placed=placed,
        expected=placed,
        correspondence={"status": "QUALIFIED", "limitation": "Review incomplete."}
        if limitations
        else {"status": "VERIFIED", "limitation": None},
        report=report,
        action_register=action_register,
        pulse_register=pulse_register,
        preflight=preflight,
        qa=file_ref(root, f"RUNS/{RUN}/QA.json", b"qa"),
        limitations=limitations,
        qualification=file_ref(
            root, f"RUNS/{RUN}/{RECORD_NAME}", limited_record(limitations, day, cutoff)
        )
        if limitations
        else None,
        times={"synthesis_done": "2027-02-09T08:30:00+00:00"},
        cutoff=cutoff,
    )
    data = canonical(manifest)
    ready = ready_document(
        manifest,
        manifest_ref=file_ref(root, f"RUNS/{RUN}/MANIFEST.json", data),
        ready_at=ready_at or day_times(day).cutoff + timedelta(minutes=70),
    )
    return canonical(ready), data, manifest

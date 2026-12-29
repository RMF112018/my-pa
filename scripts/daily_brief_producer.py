#!/usr/bin/env python3
"""The scheduled producer's one tool, inside its kit (delivery contract R06).

It has no network, no credential and no sender. The producer publishes the report and the
files itself with My PA; this makes the exact bytes, and refuses what the worker would.

    python daily_brief_producer.py plan 2027-02-09 --accountability SYNTHESIS.json \
        --register PRIOR_REGISTER.json [--ledger PRIOR_LEDGER.json] \\
        [--feedback FILE ...] [--limited] --out DIR
    python daily_brief_producer.py body 2027-02-09 --projection PROJECTION.json \
        --run-id RUN [--limitation TEXT ...] --out DIR
    python daily_brief_producer.py ready 2027-02-09 --facts FACTS.json \
        --preflight PREFLIGHT.json --root DAYS/2027-02-09 --out DIR

`plan` puts what the synthesis found and what the owner wrote in earlier notebooks on the
previous action register. It writes REGISTER.json (the next register's data, for My PA's own
version-checked update), PROJECTION.json, and PLAN.json (each action's number, tier and home,
and what each note led to).

`body` writes BODY.md and DATA.json (the `mixed` report's two parts), NOTEBOOK.pdf (for the
producer's own look; it is not published) and PREFLIGHT.json. `ready` takes the published
report's receipt and the other facts, writes MANIFEST.json and READY.json, and passes them
through the worker's own gate first. Exit `0` done, `1` refused with a closed code, `2` usage.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Sequence
from dataclasses import asdict
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from my_pa.domain.meeting.notebook import PAGE_HEIGHT, PAGE_WIDTH  # noqa: E402
from my_pa.domain.meeting.notebook_enriched import ContentHoldError  # noqa: E402
from my_pa.domain.reports.daily_accountability import (  # noqa: E402
    AccountabilityError,
    register_document,
)
from my_pa.domain.reports.daily_brief import (  # noqa: E402
    DailyBriefHold,
    FileRef,
    Preflight,
    RegisterRef,
    ReportRef,
    admit,
    canonical,
    check_placed,
    client_intent_id,
    manifest_document,
    next_day,
    notebook_of,
    ready_document,
    report_data,
    report_title,
    strict_json,
)
from my_pa.domain.reports.daily_brief_markdown import ProjectionError, compose  # noqa: E402
from my_pa.domain.reports.daily_brief_notebook import (  # noqa: E402
    PROFILE,
    layout_sha256,
    missing_words,
)
from my_pa.domain.reports.daily_feedback import AnchorsError  # noqa: E402
from my_pa.infrastructure.meeting_notebooks.render import (  # noqa: E402
    NotebookPdf,
    locate_fonts,
    page_texts,
)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write(folder: Path, name: str, data: bytes) -> None:
    with (folder / name).open("xb") as out:
        out.write(data)


def _renderer(args: argparse.Namespace) -> NotebookPdf:
    fonts = locate_fonts(str(args.fonts or HERE / "fonts"))
    if fonts is None:
        raise DailyBriefHold("fonts_missing")
    return NotebookPdf(fonts)


def plan(args: argparse.Namespace) -> dict[str, Any]:
    register, made = next_day(
        args.day,
        strict_json(args.accountability.read_bytes(), "accountability_unreadable"),
        prior=strict_json(args.register.read_bytes(), "register_unreadable"),
        feedback=[path.read_bytes() for path in args.feedback],
        measure=_renderer(args).measure,
        limited=args.limited,
        earlier=None
        if args.ledger is None
        else strict_json(args.ledger.read_bytes(), "ledger_unreadable"),
    )
    said = {
        "numbers": dict(made.numbers),
        "tiers": dict(made.tiers),
        "homes": {name: list(home) for name, home in made.homes.items()},
        "notes": [asdict(outcome) for outcome in register.outcomes],
        "asked": [asdict(outcome) for outcome in register.asked],
        "next_day": list(register.next_day),
        "not_taken_up": list(register.not_taken_up),
    }
    _write(args.out, "REGISTER.json", canonical(register_document(register)))
    _write(args.out, "PROJECTION.json", canonical(made.projection))
    _write(args.out, "PLAN.json", canonical(said))
    today = sum(tier <= 1 for tier in made.tiers.values())
    return {"obligations": len(register.items), "today": today, "notes": len(register.outcomes)}


def body(args: argparse.Namespace) -> dict[str, Any]:
    raw = args.projection.read_bytes()
    composed = compose(strict_json(raw, "projection_unreadable"), day=args.day)
    renderer = _renderer(args)
    drawn = notebook_of(args.day, composed.body, renderer.measure, limited=bool(args.limitation))
    placed = len(composed.placements)
    check_placed(composed, drawn, limitations=args.limitation, placed=placed)
    pdf, pages = renderer.render(drawn.layout), len(drawn.layout.pages)
    size = (PAGE_WIDTH, PAGE_HEIGHT)
    if renderer.check(drawn.layout, pdf, pdf, expected_pages=pages, page_size=size, regular=True):
        raise DailyBriefHold("notebook_check")
    if missing_words(drawn.brief, _texts(pdf)):
        raise DailyBriefHold("words_not_drawn")
    data = report_data(
        args.day,
        run_id=args.run_id,
        projection_sha256=_sha256(raw),
        composed=composed,
    )
    said = composed.body.encode()
    preflight = {
        "title": report_title(args.day),
        "client_intent_id": client_intent_id(args.day),
        "projection": {"bytes": len(raw), "sha256": _sha256(raw)},
        "placed": len(composed.placements),
        "body_sha256": _sha256(said),
        "body_bytes": len(said),
        "limitations": args.limitation,
        "preflight": asdict(Preflight(PROFILE, layout_sha256(drawn.layout), pages)),
        "source_to_page": [
            {
                "placement": placement.placement,
                "first_page": drawn.block_pages[placement.first][0],
                "last_page": drawn.block_pages[placement.last][1],
            }
            for placement in composed.placements
        ],
    }
    _write(args.out, "BODY.md", said)
    _write(args.out, "DATA.json", canonical(data))
    _write(args.out, "NOTEBOOK.pdf", pdf)
    _write(args.out, "PREFLIGHT.json", canonical(preflight))
    return {"pages": pages, "placed": len(composed.placements), "body_sha256": _sha256(said)}


def _texts(pdf: bytes) -> list[str]:
    import pypdfium2 as pdfium

    document = pdfium.PdfDocument(pdf)
    return [text.text for page in document for text in page_texts(page)]


def ready(args: argparse.Namespace) -> dict[str, Any]:
    facts = strict_json(args.facts.read_bytes(), "facts_fields")
    made = strict_json(args.preflight.read_bytes(), "facts_fields")
    if not isinstance(facts, dict) or not isinstance(made, dict):
        raise DailyBriefHold("facts_fields")
    try:
        # What `body` measured is not typed in again: the facts must agree with it.
        for name in ("placed", "preflight", "limitations"):
            if facts[name] != made[name]:
                raise DailyBriefHold(f"another_{name}")
        for name in ("body_bytes", "body_sha256"):
            if facts["report"][name] != made[name]:
                raise DailyBriefHold("another_body")
        if any(facts["projection"][name] != value for name, value in made["projection"].items()):
            raise DailyBriefHold("another_projection")
        manifest = manifest_document(
            args.day,
            run_id=facts["run_id"],
            lanes=facts["lanes"],
            synthesis=FileRef(**facts["synthesis"]),
            projection=FileRef(**facts["projection"]),
            placed=facts["placed"],
            expected=facts["expected"],
            correspondence=facts["correspondence"],
            report=ReportRef(**facts["report"]),
            action_register=RegisterRef(**facts["action_register"]),
            pulse_register=RegisterRef(**facts["pulse_register"]),
            preflight=Preflight(**facts["preflight"]),
            qa=FileRef(**facts["qa"]),
            limitations=tuple(facts["limitations"]),
            times=facts["times"],
        )
    except (KeyError, TypeError):
        raise DailyBriefHold("facts_fields") from None
    now = datetime.now(UTC) if args.now is None else args.now
    data = canonical(manifest)
    path = f"{args.root}/RUNS/{facts['run_id']}/MANIFEST.json"
    said = canonical(
        ready_document(manifest, manifest_ref=FileRef(path, len(data), _sha256(data)), ready_at=now)
    )
    admitted = admit(said, data, day=args.day, root=args.root, now=now)
    _write(args.out, "MANIFEST.json", data)
    _write(args.out, "READY.json", said)
    return {"status": admitted.status, "late": admitted.late, "manifest_path": path}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    first = commands.add_parser("plan")
    first.add_argument("--accountability", type=Path, required=True)
    first.add_argument("--register", type=Path, required=True, help="the previous one's data")
    first.add_argument("--ledger", type=Path, help="the previous day's candidate ledger")
    first.add_argument("--feedback", type=Path, action="append", default=[])
    first.add_argument("--limited", action="store_true", help="READY will state limitations")
    first.add_argument("--fonts", type=Path)
    one = commands.add_parser("body")
    one.add_argument("--projection", type=Path, required=True)
    one.add_argument("--run-id", required=True)
    one.add_argument(
        "--limitation",
        action="append",
        default=[],
        help="one for each limitation of the manifest, in its own words",
    )
    one.add_argument("--fonts", type=Path)
    two = commands.add_parser("ready")
    two.add_argument("--facts", type=Path, required=True)
    two.add_argument("--preflight", type=Path, required=True, help="what `body` wrote")
    two.add_argument("--root", required=True, help="the day's folder, workspace-relative")
    two.add_argument("--now", type=datetime.fromisoformat, help=argparse.SUPPRESS)
    for command in (first, one, two):
        command.add_argument("day", type=date.fromisoformat)
        command.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        run = {"plan": plan, "body": body, "ready": ready}[args.command]
        print(json.dumps(run(args), sort_keys=True))
    except (ProjectionError, AccountabilityError) as refused:
        print(json.dumps({"refused": refused.code, "where": refused.where}))
        return 1
    except AnchorsError:
        print(json.dumps({"refused": "feedback_unreadable"}))
        return 1
    except (DailyBriefHold, ContentHoldError) as refused:
        print(json.dumps({"refused": refused.code}))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""The scheduled producer's one tool, inside its kit.

It has no network, no credential and no sender. The producer publishes the report and the
files itself with My PA; this makes the exact bytes, and refuses what the worker would.

For the day's one product, the notebook PDF (contract R06, off):

    python daily_brief_producer.py qualify 2027-02-09 --case CASE.json --files DIR --out DIR
    python daily_brief_producer.py plan 2027-02-09 --accountability SYNTHESIS.json \
        --register PRIOR_REGISTER.json [--ledger PRIOR_LEDGER.json] \\
        [--feedback FILE ...] --case CASE.json --files DIR --out DIR
    python daily_brief_producer.py body 2027-02-09 --projection PROJECTION.json --plan PLAN.json \
        --case CASE.json --files DIR --out DIR
    python daily_brief_producer.py ready 2027-02-09 --facts FACTS.json \
        --preflight PREFLIGHT.json --qa QA.json --root DAYS/2027-02-09 --out DIR

Once, before the first day, from the action list of the pipeline before R06:

    python daily_brief_producer.py carry-over 2027-02-09 --earlier LIST.json \
        --projects PROJECTS.json --owner NAME --out DIR

It writes REGISTER.json, the first day's previous register, and CARRY_OVER.json, which says what
each action lacked. It stops at the first action that it cannot carry over, and names it.

`qualify` answers QUALIFIED, QUALIFIED_WITH_LIMITATIONS or BLOCKED for the day's research. It
writes DECISION.json and, for a limited day only, the private qualification file. `--files`
holds every file that the case names, as read back; their names do not matter.

`plan` puts what the synthesis found and what the owner wrote in earlier notebooks on the
previous action register. It decides the day again and refuses an action or finding that the
decision does not hold. It writes REGISTER.json (the next register's data, for My PA's own
version-checked update), PROJECTION.json, and PLAN.json (each action's number, tier and home,
what each note led to, and the digests of the other two).

`body` refuses another projection than the one that `plan` wrote. It writes BODY.md and
DATA.json (the `mixed` report's two parts), NOTEBOOK.pdf (for the producer's own look; it is
not published) and PREFLIGHT.json. `ready` takes the published report's receipt and the other
facts, writes MANIFEST.json and READY.json, and passes them through the worker's own gate
first. It refuses a register that somebody changed since the day was decided, an action
register that was not saved as `plan` wrote it, and a QA result that is not PASS for this very
notebook, page by page.

A day that My PA started itself has a `START.json` in its folder. Then
`qualify`, `plan`, `body` and `ready` take `--start START.json`: its cutoff replaces 2:45 a.m.,
the later limits move with it, and what My PA could not confirm in the night is the first
limitation.

No step writes over an earlier file, and none leaves only some of its files.

Exit `0` done, `1` refused or BLOCKED with closed codes, `2` usage, `3` from `body` alone: its
files are written and may be used, but `emails_not_as_cited` names sources that call an email
other than My PA does. They are marked in the report. Put right, `plan` and `body` run once more
into another folder.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from my_pa.domain.meeting.notebook import PAGE_HEIGHT, PAGE_WIDTH  # noqa: E402
from my_pa.domain.meeting.notebook_enriched import ContentHoldError  # noqa: E402
from my_pa.domain.reports.content import canonical_json  # noqa: E402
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
from my_pa.domain.reports.daily_carry_over import carry_over  # noqa: E402
from my_pa.domain.reports.daily_feedback import AnchorsError  # noqa: E402
from my_pa.domain.reports.daily_notebook_check import (  # noqa: E402
    STATUS,
    check_commits,
    check_findings,
    check_notebook,
    check_qa,
)
from my_pa.domain.reports.daily_qualification import (  # noqa: E402
    RECORD_NAME,
    Decision,
    Disposition,
    Files,
    decide,
)
from my_pa.domain.reports.daily_start import (  # noqa: E402
    Start,
    check_noted,
    check_started,
    read_start,
)
from my_pa.infrastructure.meeting_notebooks.render import (  # noqa: E402
    NotebookPdf,
    locate_fonts,
    page_texts,
)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write(folder: Path, files: Mapping[str, bytes]) -> None:
    """All of a step's files or, when one is there already, none."""
    if any((folder / name).exists() for name in files):
        raise DailyBriefHold("output_exists")
    for name, data in files.items():
        with (folder / name).open("xb") as out:
            out.write(data)


def _renderer(args: argparse.Namespace) -> NotebookPdf:
    fonts = locate_fonts(str(args.fonts or HERE / "fonts"))
    if fonts is None:
        raise DailyBriefHold("fonts_missing")
    return NotebookPdf(fonts)


def _start(args: argparse.Namespace) -> Start | None:
    return None if args.start is None else read_start(args.start.read_bytes(), args.day)


def _cutoff(args: argparse.Namespace) -> datetime | None:
    start = _start(args)
    return None if start is None else start.cutoff


def plan(args: argparse.Namespace) -> dict[str, Any]:
    _, decision = _decided(args)
    if decision.disposition is Disposition.BLOCKED:
        raise DailyBriefHold("blocked_by_the_decision")
    found = strict_json(args.accountability.read_bytes(), "accountability_unreadable")
    before = args.register.read_bytes()
    register, made = next_day(
        args.day,
        found,
        prior=strict_json(before, "register_unreadable"),
        feedback=[path.read_bytes() for path in args.feedback],
        measure=_renderer(args).measure,
        limitations=decision.limitations,
        absent=[name for name, state in decision.lanes.items() if state == "ABSENT"],
        cutoff=_cutoff(args),
        undated=decision.undated,
        set_aside=decision.set_aside,
        unchecked=() if (start := _start(args)) is None else start.notes,
        earlier=None
        if args.ledger is None
        else strict_json(args.ledger.read_bytes(), "ledger_unreadable"),
    )
    if isinstance(found, dict):  # `next_day` has refused anything else
        check_findings(decision, found, register_sha256=_sha256(before))
    saved, planned = register_document(register), canonical(made.projection)
    said = {
        "projection_sha256": _sha256(planned),
        # What My PA answers as `decoded_sha256` when it holds exactly this as JSON content.
        "register_content_sha256": _sha256(canonical_json(saved)),
        "numbers": dict(made.numbers),
        "tiers": dict(made.tiers),
        "homes": {name: list(home) for name, home in made.homes.items()},
        "notes": [asdict(outcome) for outcome in register.outcomes],
        "asked": [asdict(outcome) for outcome in register.asked],
        "next_day": list(register.next_day),
        "not_taken_up": list(register.not_taken_up),
    }
    files = {
        "REGISTER.json": canonical(saved),
        "PROJECTION.json": planned,
        "PLAN.json": canonical(said),
    }
    _write(args.out, files)
    today = sum(tier <= 1 for tier in made.tiers.values())
    return {"obligations": len(register.items), "today": today, "notes": len(register.outcomes)}


def carried(args: argparse.Namespace) -> dict[str, Any]:
    projects = strict_json(args.projects.read_bytes(), "projects_unreadable")
    if not isinstance(projects, dict) or any(not isinstance(n, str) for n in projects.values()):
        raise DailyBriefHold("projects_unreadable")
    earlier = strict_json(args.earlier.read_bytes(), "earlier_list_unreadable")
    register, said = carry_over(
        earlier, day=args.day, owner=args.owner, projects=projects, recorded_at=args.recorded_at
    )
    _write(args.out, {"REGISTER.json": canonical(register), "CARRY_OVER.json": canonical(said)})
    return {"actions": said["count"], "states": said["states"], "list_of": said["list_of"]}


def body(args: argparse.Namespace) -> dict[str, Any]:
    case, decision = _decided(args)
    limitations = list(decision.limitations)
    raw = args.projection.read_bytes()
    planned = strict_json(args.plan.read_bytes(), "plan_unreadable")
    if not isinstance(planned, dict) or planned.get("projection_sha256") != _sha256(raw):
        raise DailyBriefHold("another_projection")  # words put in after the decision
    projection = strict_json(raw, "projection_unreadable")
    composed = compose(projection, day=args.day)
    if not isinstance(projection, dict):  # `compose` has refused it already
        raise DailyBriefHold("projection_unreadable")
    renderer = _renderer(args)
    drawn = notebook_of(
        args.day,
        composed.body,
        renderer.measure,
        limited=bool(limitations),
        cutoff=_cutoff(args),
    )
    placed = len(composed.placements)
    check_notebook(decision, case, projection, composed.texts)
    check_placed(composed, drawn, limitations=limitations, placed=placed)
    if (start := _start(args)) is not None:
        check_noted(start, composed.texts)
    pdf, pages = renderer.render(drawn.layout), len(drawn.layout.pages)
    size = (PAGE_WIDTH, PAGE_HEIGHT)
    if renderer.check(drawn.layout, pdf, pdf, expected_pages=pages, page_size=size, regular=True):
        raise DailyBriefHold("notebook_check")
    if missing_words(drawn.brief, _texts(pdf)):
        raise DailyBriefHold("words_not_drawn")
    data = report_data(
        args.day,
        run_id=case["run_id"],
        projection_sha256=_sha256(raw),
        composed=composed,
    )
    said = composed.body.encode()
    preflight = {
        "title": report_title(args.day),
        "client_intent_id": client_intent_id(args.day),
        "projection": {"bytes": len(raw), "sha256": _sha256(raw)},
        "register_content_sha256": planned["register_content_sha256"],
        "synthesis": {name: case["synthesis"]["receipt"][name] for name in ("bytes", "sha256")},
        "placed": len(composed.placements),
        "body_sha256": _sha256(said),
        "body_bytes": len(said),
        "limitations": limitations,
        "run_id": case["run_id"],
        "lanes": dict(decision.lanes),
        "heads": dict(decision.heads),
        "qualification": None
        if decision.record is None
        else {"bytes": len(decision.record), "sha256": _sha256(decision.record)},
        "preflight": asdict(Preflight(PROFILE, layout_sha256(drawn.layout), pages)),
        "notebook": {"bytes": len(pdf), "sha256": _sha256(pdf)},
        "source_to_page": [
            {
                "placement": placement.placement,
                "first_page": drawn.block_pages[placement.first][0],
                "last_page": drawn.block_pages[placement.last][1],
            }
            for placement in composed.placements
        ],
    }
    if composed.own_wording:
        # Not refused: they are marked in the report. Put right, the day is prepared once more.
        preflight["emails_not_as_cited"] = {
            "count": len(composed.own_wording),
            "lines": [{"where": where, "text": text} for where, text in composed.own_wording],
            "wanted": "Email from NAME at TIME on MM/DD/YYYY with subject SUBJECT: copy the"
            " `citation` that records.cite answers for the message.",
        }
    files = {
        "BODY.md": said,
        "DATA.json": canonical(data),
        "NOTEBOOK.pdf": pdf,
        "PREFLIGHT.json": canonical(preflight),
    }
    _write(args.out, files)
    answer = {
        "pages": pages,
        "placed": len(composed.placements),
        "body_sha256": _sha256(said),
        "notebook_sha256": _sha256(pdf),
    }
    if composed.own_wording:
        answer["emails_not_as_cited"] = preflight["emails_not_as_cited"]
    return answer


#: `body` wrote all its files and they may be used; it names emails that are worth putting right.
OWN_WORDING_LEFT = 3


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
        for name in ("run_id", "placed", "preflight", "limitations"):
            if facts[name] != made[name]:
                raise DailyBriefHold(f"another_{name}")
        for name in ("body_bytes", "body_sha256"):
            if facts["report"][name] != made[name]:
                raise DailyBriefHold("another_body")
        for name in ("projection", "synthesis"):
            if any(facts[name][key] != value for key, value in made[name].items()):
                raise DailyBriefHold(f"another_{name}")
        if {name: lane["status"] for name, lane in facts["lanes"].items()} != made["lanes"]:
            raise DailyBriefHold("another_lanes")
        registers = ("action_register", "pulse_register")
        named = {name: facts[name] for name in registers}
        check_commits(made["heads"], named, facts["commits"])
        if named["action_register"]["content_sha256"] != made["register_content_sha256"]:
            raise DailyBriefHold("register_not_saved")
        looked = args.qa.read_bytes()
        if (facts["qa"]["bytes"], facts["qa"]["sha256"]) != (len(looked), _sha256(looked)):
            raise DailyBriefHold("another_qa")
        check_qa(
            looked,
            day=args.day,
            run_id=made["run_id"],
            notebook_sha256=made["notebook"]["sha256"],
            pages=made["preflight"]["pages"],
        )
        held = facts["qualification"]
        pin = None if held is None else {name: held[name] for name in ("bytes", "sha256")}
        if pin != made["qualification"]:
            raise DailyBriefHold("another_qualification")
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
            qualification=None if held is None else FileRef(**held),
            times=facts["times"],
            cutoff=_cutoff(args),
        )
    except (AttributeError, KeyError, TypeError):
        raise DailyBriefHold("facts_fields") from None
    now = datetime.now(UTC) if args.now is None else args.now
    data = canonical(manifest)
    path = f"{args.root}/RUNS/{facts['run_id']}/MANIFEST.json"
    said = canonical(
        ready_document(manifest, manifest_ref=FileRef(path, len(data), _sha256(data)), ready_at=now)
    )
    start = _start(args)
    admitted = admit(said, data, day=args.day, root=args.root, now=now, times=start and start.times)
    if start is not None:
        check_started(start, admitted.limitations)
    _write(args.out, {"MANIFEST.json": data, "READY.json": said})
    return {"status": admitted.status, "late": admitted.late, "manifest_path": path}


def _decided(args: argparse.Namespace) -> tuple[dict[str, Any], Decision]:
    case = strict_json(args.case.read_bytes(), "case_unreadable")
    if not isinstance(case, dict) or case.get("operating_date") != args.day.isoformat():
        raise DailyBriefHold("case_of_another_day")
    held = [path.read_bytes() for path in sorted(args.files.rglob("*")) if path.is_file()]
    return case, decide(case, Files.of(held), _start(args))


def qualify(args: argparse.Namespace) -> dict[str, Any]:
    _, made = _decided(args)
    said = {
        "operating_date": args.day.isoformat(),
        "disposition": made.disposition.value,
        "reasons": list(made.reasons),
        "ordinary": dict(made.ordinary),
        "status": STATUS.get(made.disposition),
        "limitations": list(made.limitations),
        "included": [item["id"] for item in made.included],
        "excluded": dict(made.excluded),
    }
    files = {"DECISION.json": canonical(said)}
    if made.record is not None:
        files[RECORD_NAME] = made.record
    _write(args.out, files)
    return {
        "disposition": made.disposition.value,
        "refused": list(made.reasons),
        "included": len(made.included),
        "excluded": len(made.excluded),
        "limitations": len(made.limitations),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    first = commands.add_parser("plan")
    first.add_argument("--accountability", type=Path, required=True)
    first.add_argument("--register", type=Path, required=True, help="the previous one's data")
    first.add_argument("--ledger", type=Path, help="the previous day's candidate ledger")
    first.add_argument("--feedback", type=Path, action="append", default=[])
    first.add_argument("--fonts", type=Path)
    one = commands.add_parser("body")
    one.add_argument("--projection", type=Path, required=True)
    one.add_argument("--plan", type=Path, required=True, help="PLAN.json, as `plan` wrote it")
    one.add_argument("--fonts", type=Path)
    two = commands.add_parser("ready")
    two.add_argument("--facts", type=Path, required=True)
    two.add_argument("--preflight", type=Path, required=True, help="what `body` wrote")
    two.add_argument("--qa", type=Path, required=True, help="the published QA result")
    two.add_argument("--root", required=True, help="the day's folder, workspace-relative")
    two.add_argument("--now", type=datetime.fromisoformat, help=argparse.SUPPRESS)
    three = commands.add_parser("qualify")
    four = commands.add_parser("carry-over")
    four.add_argument("--earlier", type=Path, required=True, help="the earlier list's data")
    four.add_argument("--projects", type=Path, required=True, help="each project id's name")
    four.add_argument("--owner", required=True, help="as the earlier list writes the name")
    four.add_argument(
        "--recorded-at",
        type=datetime.fromisoformat,
        help="when My PA stored this version of the list, with its zone",
    )
    for command in (first, one, three):
        command.add_argument("--case", type=Path, required=True)
        command.add_argument("--files", type=Path, required=True, help="the files the case names")
    for command in (first, one, two, three, four):
        command.add_argument("day", type=date.fromisoformat)
        command.add_argument("--out", type=Path, required=True)
    for command in (first, one, two, three):
        command.add_argument("--start", type=Path, help="the day's START.json, if it has one")
    args = parser.parse_args(argv)
    try:
        run = {
            "plan": plan,
            "body": body,
            "ready": ready,
            "qualify": qualify,
            "carry-over": carried,
        }
        said = run[args.command](args)
        print(json.dumps(said, sort_keys=True))
        if "emails_not_as_cited" in said:
            return OWN_WORDING_LEFT
        return int(said.get("disposition") == Disposition.BLOCKED)
    except (ProjectionError, AccountabilityError) as refused:
        print(json.dumps({"refused": refused.code, "where": refused.where}))
        return 1
    except AnchorsError:
        print(json.dumps({"refused": "feedback_unreadable"}))
        return 1
    except (DailyBriefHold, ContentHoldError) as refused:
        print(json.dumps({"refused": refused.code}))
        return 1
    except OSError:  # its own words would show a path
        print(json.dumps({"refused": "file_or_folder"}))
        return 1
    except (RecursionError, ValueError, TypeError, ArithmeticError, KeyError, AttributeError):
        print(json.dumps({"refused": "input_not_readable"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

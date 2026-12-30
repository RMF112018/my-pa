"""MPI-DDEP I05: two synthetic days through the isolated composition, and what must come of them.

The main day is Tuesday 19 January 2027, after a weekend and a Monday holiday. The other is
Monday 15 March 2027, the first business day after the clocks went forward. Every Meeting,
source and brief is invented. `EXPECTED` was written before the first run.

    PYTHONPATH=src:. python -m tests.ddep_integration.day --database-url URL --out FOLDER

`URL` names a local, throwaway, migrated and empty database (`composition` refuses others).
"""

from __future__ import annotations

import argparse
import json
import time
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text

from my_pa.contracts.ports import NotebookDeliveryError
from my_pa.domain.meeting.notebook_edition import EditionPhase, EditionState
from my_pa.domain.meeting.prep_dispatch import JobState, Phase, ReleaseEvidence
from my_pa.domain.meeting.prep_roster import EligibilityRules
from tests.ddep_integration.composition import MINUTE, PRINCIPAL, Composition, Meet, _id
from tests.ddep_integration.envelopes import Ref, newer

ET = ZoneInfo("America/New_York")
STEP = 5 * MINUTE
WORK = {Phase.INITIAL: 40, Phase.REFRESH: 10}


def et(*parts: int) -> datetime:
    return datetime(*parts, tzinfo=ET).astimezone(UTC)  # type: ignore[arg-type,misc]


def tue(hour: int, minute: int = 0) -> datetime:
    return et(2027, 1, 19, hour, minute)


STANDUP = """## Purpose
- Daily standup of the synthetic team
## Alice Crane: open items
- 01 · `SYN-ST-0001` · Pump room review
- 02 · `SYN-ST-0002` · Fence permit
## Evan Bode: open items
- 03 · `SYN-ST-0003` · Lift delivery date
"""


def brief(name: str, budget: str = "$750k") -> str:
    return (
        f"## Purpose\n- Agree the next steps of {name}\n"
        f"## Questions to raise\n- **Alice Crane:** when does the lift arrive?"
        f" [cmsg_a1b2c3d4 | email_Crane_Alice_01/08/27]\n"
        f"## Decisions\n- Budget is {budget} for package A"
        f" [cmsg_a1b2c3d5 | email_Bode_Evan_01/07/27]\n"
    )


FRIDAY = et(2027, 1, 15, 8)
SIX = {
    # Six that overlap or touch, with two slots.
    "standup": Meet("standup", tue(8), "TBR Standup", series="standup"),
    "overlap": Meet("overlap", tue(8, 30), "Crane scope review"),
    "adjacent": Meet("adjacent", tue(9), "Permit review"),
    "chain": Meet("chain", tue(9, 30), "Lift logistics"),
    "touch": Meet("touch", tue(10), "Package A buyout"),
    "late_morning": Meet("late_morning", tue(10, 30), "Fence design"),
}
REST = {
    # 04:00 after a holiday weekend: its work falls on Friday.
    "early": Meet("early", tue(4), "Overnight pour call"),
    "excluded": Meet("excluded", tue(14), "Personal errand", series="excluded"),
    # The same words in another series: it is not excluded.
    "namesake": Meet("namesake", tue(14, 30), "Personal errand", series="namesake"),
    "twin_a": Meet("twin_a", tue(13), "Synthetic twin"),
    "twin_b": Meet("twin_b", tue(13), "Synthetic twin"),
    "cancelled": Meet("cancelled", tue(11, 30), "Roof mockup"),
    "moved": Meet("moved", tue(12), "Steel sequence"),
    "no_source": Meet("no_source", tue(13, 30), "Elevator inspection"),
    "lost_worker": Meet("lost_worker", tue(16), "Garage waterproofing"),
    "lost_submit": Meet("lost_submit", tue(16, 30), "Facade samples"),
    "lost_upload": Meet("lost_upload", tue(17), "Loading dock"),
    "by_hand": Meet("by_hand", tue(17, 30), "Landscape review"),
    "alone": Meet("alone", tue(15), "Focus time", emails=("owner@example.com",)),
    "all_day": Meet("all_day", tue(0), "Site closed", minutes=1440),
    "saturday": Meet("saturday", et(2027, 1, 16, 10), "Weekend walk"),
    "late_add": Meet("late_add", tue(18), "Late change order"),  # added at 16:30
    "older": Meet("older", tue(18, 30), "Signage"),  # the older step delivered it before
}
MEETS = {**SIX, **REST}

#: Frozen before the first run; two rows were corrected after it (CHANGES in the return: the
#: late addition is refreshed, and a Meeting with an older notebook gets an update).
#: `prep`: versions written. `primary` and `updates`: notebooks that reached the mock cloud.
#: `refresh`: what the status says of it at the end.
EXPECTED: dict[str, dict[str, Any]] = {
    "standup": {"fate": "eligible", "prep": 1, "primary": 1, "updates": 0,
                "refresh": "no_change_verified"},
    "overlap": {"fate": "eligible", "prep": 2, "primary": 1, "updates": 1,
                "refresh": "not_checked"},  # its last word is the update itself
    "adjacent": {"fate": "eligible", "prep": 1, "primary": 1, "updates": 0,
                 "refresh": "no_change_verified"},  # COR-02: compared, a change of form only
    "chain": {"fate": "eligible", "prep": 1, "primary": 1, "updates": 0,
              "refresh": "no_change_verified"},  # after a refused false "no change"
    "touch": {"fate": "eligible", "prep": 1, "primary": 1, "updates": 0,
              "refresh": "no_change_verified"},
    "late_morning": {"fate": "eligible", "prep": 1, "primary": 1, "updates": 0,
                     "refresh": "no_change_verified"},
    "early": {"fate": "eligible", "prep": 1, "primary": 1, "updates": 0,
              "refresh": "no_change_verified"},
    "excluded": {"fate": "excluded", "prep": 0, "primary": 1, "updates": 0, "refresh": "no_prep"},
    "namesake": {"fate": "eligible", "prep": 1, "primary": 1, "updates": 0,
                 "refresh": "no_change_verified"},
    "twin_a": {"fate": "held_duplicate", "prep": 0, "primary": 1, "updates": 0,
               "refresh": "no_prep"},
    "twin_b": {"fate": "held_duplicate", "prep": 0, "primary": 1, "updates": 0,
               "refresh": "no_prep"},
    "cancelled": {"fate": "cancelled", "prep": 0, "primary": 0, "updates": 0,
                  "refresh": "nothing_delivered_yet"},
    "moved": {"fate": "eligible", "prep": 2, "primary": 1, "updates": 1,
              "refresh": "no_change_verified"},
    "no_source": {"fate": "eligible", "prep": 0, "primary": 1, "updates": 0,
                  "refresh": "no_prep"},
    "lost_worker": {"fate": "eligible", "prep": 1, "primary": 1, "updates": 0,
                    "refresh": "no_change_verified"},
    "lost_submit": {"fate": "eligible", "prep": 1, "primary": 1, "updates": 0,
                    "refresh": "no_change_verified"},
    "lost_upload": {"fate": "eligible", "prep": 1, "primary": 1, "updates": 0,
                    "refresh": "delivery_uncertain"},
    "by_hand": {"fate": "eligible", "prep": 2, "primary": 1, "updates": 0,
                "refresh": "material_change_not_delivered"},
    "alone": {"fate": "eligible", "prep": 1, "primary": 0, "updates": 0,
              "refresh": "nothing_delivered_yet"},
    "all_day": {"fate": "all_day", "prep": 0, "primary": 1, "updates": 0, "refresh": "no_prep"},
    "saturday": {"fate": "non_business_day", "prep": 0, "primary": 0, "updates": 0,
                 "refresh": "nothing_delivered_yet"},
    "late_add": {"fate": "eligible", "prep": 1, "primary": 1, "updates": 0,
                 "refresh": "no_change_verified"},
    "older": {"fate": "eligible", "prep": 1, "primary": 0, "updates": 1,
              "refresh": "no_change_verified"},  # the older notebook is its primary
}  # fmt: skip


@dataclass
class Day:
    """The run, and what is counted while it goes."""

    comp: Composition
    meets: dict[str, Meet]
    workers: tuple[str, ...] = ("one", "two")
    most_at_once: int = 0
    #: What must stay empty.
    faults: list[str] = field(default_factory=list)
    alerts: Counter[str] = field(default_factory=Counter)
    notices: list[Any] = field(default_factory=list)
    said_of_a_device: set[str] = field(default_factory=set)
    dispositions: dict[str, int] = field(default_factory=dict)
    fates: dict[str, str] = field(default_factory=dict)
    seconds: dict[str, float] = field(default_factory=dict)
    steps: int = 0
    events: list[tuple[str, str]] = field(default_factory=list)

    def note(self, what: str) -> None:
        self.events.append((self.comp.clock.now.isoformat(), what))

    def timed(self, name: str, call: Any) -> Any:  # noqa: ANN401
        since = time.monotonic()
        try:
            return call()
        finally:
            self.seconds[name] = self.seconds.get(name, 0.0) + time.monotonic() - since

    def step(self, *, notebooks: bool = True) -> None:
        comp = self.comp
        self.steps += 1
        report = self.timed("dispatcher_tick", comp.tick)
        self.alerts.update(alert.code.value for alert in report.alerts)
        self.dispositions = {k.value: n for k, n in report.dispositions.items()}
        for name in self.workers:
            self.timed("worker_step", lambda name=name: comp.work(name, WORK))
        live = comp.live()
        self.most_at_once = max(self.most_at_once, len(live))
        if len(live) > comp.policy.research_slots:
            self.faults.append(f"slots:{comp.clock.now}")
        if len({job.job_id for job in live}) != len(live):
            self.faults.append(f"two_claims:{comp.clock.now}")
        if notebooks:
            tick = self.timed("notebook_tick", comp.notebooks)
            self.alerts.update(word for word, _ in tick.alerts)
            self.notices.extend(tick.notices)

    def until(self, end: datetime, *, notebooks: bool = True, step: timedelta = STEP) -> None:
        while self.comp.clock.now < end:
            self.step(notebooks=notebooks)
            self.comp.clock.now = min(end, self.comp.clock.now + step)

    def statuses(self) -> dict[str, dict[str, Any]]:
        answers = {key: self.comp.status(meet) for key, meet in self.meets.items()}
        for answer in answers.values():
            self.said_of_a_device.add(answer["device"])
            self.said_of_a_device.update(e["device"] for e in answer["editions"])
        return answers


def rules() -> EligibilityRules:
    return EligibilityRules(
        excluded_series_titles=frozenset(),
        excluded_titles=frozenset(),
        excluded_series_ids=frozenset({_id("mser", "excluded")}),
    )


def sources(comp: Composition, meet: Meet, at: datetime) -> None:
    comp.desk.lanes[meet.meeting_id] = {
        "project_log": (Ref(f"log-{meet.key}", "v1", at),),
        "mail": (Ref(f"mail-{meet.key}", "v1", at),),
        "calendar": (Ref(f"calendar-{meet.key}", "v1", at),),
    }


def main_day(url: str, root: Path) -> Day:
    comp = Composition(url, root, FRIDAY, rules())
    day = Day(comp, dict(MEETS))
    for key, meet in MEETS.items():
        sources(comp, meet, FRIDAY - timedelta(days=1))
        text_ = STANDUP if key == "standup" else brief(meet.title)
        comp.desk.briefs[(meet.meeting_id, 1)] = text_
        if key != "late_add":
            comp.put(meet)
    ids = {key: meet.meeting_id for key, meet in MEETS.items()}
    lanes = comp.desk.lanes
    # A source that is never complete: the worker reads it, and may not hand over.
    lanes[ids["no_source"]] = {"project_log": (Ref("future", "v1", tue(23)),)}
    _older_notebook(comp, MEETS["older"])
    comp.native.lose_before.add(ids["lost_submit"])

    day.until(et(2027, 1, 15, 21))
    day.until(et(2027, 1, 19, 3), step=30 * MINUTE)  # the weekend and the holiday
    day.until(tue(6, 30))
    # Sources that move on after the first prep was read.
    mail = lanes[ids["overlap"]]["mail"][0]
    lanes[ids["overlap"]] = {**lanes[ids["overlap"]], "mail": (newer(mail, version="v2"),)}
    comp.desk.briefs[(ids["overlap"], 2)] = brief(MEETS["overlap"].title, "$870k")
    # An old fact, added to its source only now.
    old = Ref("mail-old", "v1", tue(6, 30), event_at=et(2026, 12, 1, 9))
    lanes[ids["adjacent"]] = {
        **lanes[ids["adjacent"]], "mail": (*lanes[ids["adjacent"]]["mail"], old),
    }  # fmt: skip
    # Another place in the same source, and a worker that says "no change" all the same.
    log = lanes[ids["chain"]]["project_log"][0]
    lanes[ids["chain"]] = {
        **lanes[ids["chain"]], "project_log": (newer(log, locator="item-9"),),
    }  # fmt: skip
    comp.desk.lies.add(ids["chain"])
    day.note("sources changed for three Meetings")

    day.until(tue(7, 20))
    comp.put(replace(MEETS["cancelled"], status="cancelled"))
    day.note("cancelled while a worker prepares it")
    day.until(tue(7, 30))
    counts = comp.older_step()  # both first Meetings are inside its hour
    day.note(f"older step, scheduled: {counts}")
    if set(counts) - {"edition_owned"}:
        day.faults.append(f"older_step:{counts}")
    direct = comp.older.deliver_now(PRINCIPAL, ids["standup"], recheck=True).code
    day.note(f"older step, direct command: {direct}")
    if direct != "edition_owned":
        day.faults.append(f"direct_command:{direct}")

    day.until(tue(8, 5))
    comp.restart()
    day.note("restart of everything")

    day.until(tue(10, 0))
    day.meets["moved"] = replace(MEETS["moved"], start=tue(19), title="Steel sequence, moved")
    comp.put(day.meets["moved"])
    comp.desk.briefs[(ids["moved"], 2)] = brief("the moved steel sequence", "$910k")
    day.note("moved after its notebook was sent")

    # One worker takes the Meeting at 16:00 and is never heard of again.
    while comp.clock.now < tue(15):
        day.step()
        for name, work in list(comp.workers.items()):
            job = comp.ledger.get(work.job_id)
            mine = job is not None and job.meeting_id == ids["lost_worker"]
            if mine and job.phase is Phase.INITIAL and job.attempt == 1:
                del comp.workers[name]
                day.note("a worker died with its claim")
        for job in comp.ledger.latest_revision(ids["lost_worker"]):
            if job.reason == "claim_expired":
                evidence = ReleaseEvidence("synthetic-supervisor", "synthetic-receipt")
                if comp.dispatch.release(job.job_id, evidence):
                    day.note("named release of the expired claim")
        _late_cares(comp, day, ids)
        comp.clock.now += STEP
    while comp.clock.now < tue(20):
        day.step()
        _late_cares(comp, day, ids)
        comp.clock.now += STEP
    return day


def _late_cares(comp: Composition, day: Day, ids: dict[str, str]) -> None:
    """Things that happen at their time in the afternoon."""
    now = comp.clock.now
    said = {what for _, what in day.events}

    def once(what: str, at: datetime) -> bool:
        if now >= at and what not in said:
            day.note(what)
            return True
        return False

    if once("an answer of the cloud gets lost", tue(13, 55)):
        comp.cloud.before_create = lambda: _lose(comp, ids["lost_upload"])
    if once("a prep written by somebody else", tue(17, 0)):
        comp.prep_by_hand(MEETS["by_hand"], brief("somebody else's landscape", "$1"))
    if once("added late", tue(16, 30)):
        comp.put(MEETS["late_add"])
    for job in comp.ledger.latest_revision(ids["lost_submit"]):
        if job.state is JobState.UNCERTAIN and now - (job.lease_until or now) >= 0 * MINUTE:
            evidence = ReleaseEvidence("synthetic-supervisor", "checked: nothing was written")
            if comp.dispatch.release(job.job_id, evidence):
                day.note("named release of the uncertain write")


def _lose(comp: Composition, meeting_id: str) -> None:
    """The document of this one Meeting arrives, its answer does not."""
    rows = comp.store.editions([meeting_id])
    lost = any(row.state is EditionState.SENDING for row in rows)
    comp.cloud.create_error = NotebookDeliveryError("timeout") if lost else None
    comp.cloud.lands = False


def _older_notebook(comp: Composition, meet: Meet) -> None:
    with comp.engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO knowledge.meeting_notebook_deliveries (principal_id, meeting_id,"
                " prep_version_number, kind, status, pdf_sha256, page_count, remote_path,"
                " attempts, delivered_at, created_at, updated_at) VALUES (:me, :id, 0, 'regular',"
                " 'delivered', :sha, 5, '/Synthetic/Older/signage', 1, :at, :at, :at)"
            ),
            {"me": PRINCIPAL, "id": meet.meeting_id, "sha": "a" * 64, "at": FRIDAY},
        )


DST = {
    "dst_early": Meet("dst_early", et(2027, 3, 15, 4), "Night shift handover"),
    "dst_morning": Meet("dst_morning", et(2027, 3, 15, 10), "Monday coordination"),
}
DST_EXPECTED = {
    key: {"fate": "eligible", "prep": 1, "primary": 1, "updates": 0,
          "refresh": "no_change_verified"}
    for key in DST
}  # fmt: skip


def dst_day(url: str, root: Path) -> Day:
    begin = et(2027, 3, 12, 8)
    comp = Composition(url, root, begin, rules())
    day = Day(comp, dict(DST))
    for meet in DST.values():
        sources(comp, meet, begin - timedelta(days=1))
        comp.desk.briefs[(meet.meeting_id, 1)] = brief(meet.title)
        comp.put(meet)
    day.until(et(2027, 3, 12, 22))
    day.until(et(2027, 3, 15, 0), step=60 * MINUTE)
    day.until(et(2027, 3, 15, 11))
    return day


# ------------------------------------------------------------------ the reckoning


def reckoning(day: Day, expected: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """From the tables and the mock cloud, not from what the parts say of themselves."""
    comp = day.comp
    answers = day.statuses()
    with comp.engine.connect() as connection:
        preps = connection.execute(
            text(
                "SELECT meeting_id, version_number, content_sha256, recorded_at"
                " FROM knowledge.meeting_prep_versions ORDER BY 1, 2"
            )
        ).all()
    rows, wrong = {}, []
    docs = {path: doc.pdf for path, doc in comp.cloud.docs.items()}
    for key, meet in day.meets.items():
        mine = [p for p in preps if p[0] == meet.meeting_id]
        editions = comp.store.editions([meet.meeting_id])
        sent = [e for e in editions if e.state.possibly_sent]
        jobs = comp.ledger.latest_revision(meet.meeting_id)
        first = next((j for j in jobs if j.phase is Phase.INITIAL), None)
        fate = "eligible" if first is not None else _fate(day, meet)
        if first is not None and first.state is JobState.CANCELLED:
            fate = "cancelled"
        if first is not None and "held_duplicate" in (*first.holds, first.reason):
            fate = "held_duplicate"
        primaries = [e for e in sent if e.phase is EditionPhase.PRIMARY]
        got = {
            "fate": fate, "prep": len(mine), "primary": len(primaries),
            "updates": len(sent) - len(primaries), "refresh": answers[key]["refresh"],
        }  # fmt: skip
        if got != expected[key]:
            wrong.append({"meeting": key, "expected": expected[key], "got": got})
        rows[key] = {**got, "timing": _timing(meet, first, primaries, mine)}
        for edition in sent:
            at = edition.possible_effect_at
            if at is None or at >= edition.start_at:
                day.faults.append(f"sent_after_the_start:{key}")
            shown = [p for p in mine if p[1] == edition.prep_version]
            if edition.prep_version and (not shown or shown[0][2] != edition.prep_sha256):
                day.faults.append(f"shows_another_prep:{key}")
            if edition.state is EditionState.CONFIRMED and edition.remote_path not in docs:
                day.faults.append(f"confirmed_without_a_document:{key}")
        for at, meeting_id, _ in comp.native.sent:
            if meeting_id == meet.meeting_id and at >= meet.start:
                day.faults.append(f"submitted_after_the_start:{key}")
        digests = [p[2] for p in mine]
        if len(digests) != len(set(digests)):
            day.faults.append(f"the_same_prep_twice:{key}")
        if len(primaries) > 1:
            day.faults.append(f"two_primaries:{key}")
    if len(comp.cloud.calls) != len(set(comp.cloud.calls)):
        day.faults.append("one_name_sent_twice")
    if comp.uploader.puts:
        day.faults.append("the_older_step_sent_something")
    if day.said_of_a_device != {"unknown"}:
        day.faults.append(f"said_of_a_device:{sorted(day.said_of_a_device)}")
    return {
        "meetings": len(day.meets),
        "accounted_for": len(rows),
        "as_expected": len(rows) - len(wrong),
        "wrong": wrong,
        "faults": day.faults,
        "slots": comp.policy.research_slots,
        "most_slots_in_use": day.most_at_once,
        "submits": len(comp.native.sent),
        "prep_versions": len(preps),
        "cloud_creates": len(comp.cloud.calls),
        "cloud_documents": len(docs),
        "refused_hand_overs": [
            {"meeting": _key(day, m), "phase": phase, "reasons": list(reasons)}
            for m, phase, reasons in comp.refusals
        ],
        "alerts": dict(sorted(day.alerts.items())),
        "device": sorted(day.said_of_a_device),
        "events": day.events,
        "rows": rows,
        "steps": day.steps,
        "measured_seconds": {k: round(v, 3) for k, v in day.seconds.items()},
    }


def _key(day: Day, meeting_id: str) -> str:
    return next(key for key, meet in day.meets.items() if meet.meeting_id == meeting_id)


def _fate(day: Day, meet: Meet) -> str:
    from my_pa.domain.meeting.prep_roster import classify

    before = meet.start - timedelta(minutes=1)
    rows = [day.comp.roster.occurrence(m.meeting_id) for m in day.meets.values()]
    found = classify([row for row in rows if row is not None], day.comp.rules, before)
    return found[meet.meeting_id].value


def _timing(meet: Meet, first: Any, primaries: Any, preps: Any) -> dict[str, Any]:  # noqa: ANN401
    """Fictional times. The device target cannot be met by a mock and never is said to be."""
    answer: dict[str, Any] = {"device_t_minus_120": "unknown"}
    if first is not None and first.completed_at is not None and preps:
        left = meet.start - first.completed_at
        answer["native_minutes_before"] = int(left.total_seconds() // 60)
        answer["native_t_minus_180"] = (
            "met" if first.completed_at <= first.native_deadline
            else "late_notice" if first.known_at > first.native_deadline - 60 * MINUTE
            else "late"
        )  # fmt: skip
    elif first is not None:
        answer["native_t_minus_180"] = f"not_written:{first.state.value}:{first.reason}"
    if primaries:
        done = primaries[0].confirmed_at
        answer["mock_cloud_confirmed_minutes_before"] = (
            None if done is None
            else int((primaries[0].start_at - done).total_seconds() // 60)
        )  # fmt: skip
    return answer


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--database-url", required=True)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--day", choices=("main", "dst"), default="main")
    args = parser.parse_args()
    root = args.out / f"files-{args.day}"
    root.mkdir(parents=True)
    run, expected = (main_day, EXPECTED) if args.day == "main" else (dst_day, DST_EXPECTED)
    day = run(args.database_url, root)
    answer = reckoning(day, expected)
    (args.out / f"day-{args.day}.json").write_text(json.dumps(answer, indent=1, default=str) + "\n")
    (args.out / f"worker-log-{args.day}.json").write_text(json.dumps(day.comp.log, indent=1) + "\n")
    shown = args.out / f"cloud-{args.day}"
    shown.mkdir()
    for path, doc in day.comp.cloud.docs.items():
        (shown / f"{path.rpartition('/')[2]}.pdf").write_bytes(doc.pdf)
    keys = ("meetings", "accounted_for", "as_expected", "wrong", "faults", "most_slots_in_use")
    print(json.dumps({k: answer[k] for k in keys}, indent=1, default=str))
    return 0 if not answer["wrong"] and not answer["faults"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

"""The day's accountability as the report's projection: the opening, then all of it.

Pure and deterministic. `plan` takes the day's register (`daily_accountability.advance`) and
gives every obligation one printed number, one tier and one home:

* **My day** (page 1): what needs intervention now, whoever acts; the owner's own actions;
  whom the owner owes a response;
* **Team and issues requiring intervention** (page 2, or page 1 on a quiet day): each
  person's deliverables, the issues to settle, and what others are waited for;
* **Today's additional actions** (first on page 3): every row the opening had no room for.
  The opening then has one line for them for each person, recipient or situation, with their
  numbers. Nothing is left out, and no type is made smaller;
* a **dossier** for each of those, the whole **register**, everything the owner **owes**,
  the 13 **Pulse** measures, what the owner's **notes** led to, and the **coverage**.

`fits` draws the opening and says how many pages it takes, or which section is too long.
What needs intervention now is never grouped: when even groups do not fit, there is no
report (`AccountabilityError`).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Final

from my_pa.domain.reports.daily_accountability import (
    AccountabilityError,
    Evidence,
    Obligation,
    Outcome,
    Register,
    due_said,
    firm,
    governing,
    latest_evidence,
    tier,
    working_days_after,
)
from my_pa.domain.reports.daily_brief_markdown import PROJECTION_SCHEMA
from my_pa.domain.reports.daily_brief_notebook import OPENING, TOPICS
from my_pa.domain.reports.daily_feedback import printable

__all__ = ["ADDITIONAL", "PULSE_KEYS", "Coverage", "Plan", "plan"]

ADDITIONAL: Final = "Today's additional actions"
_DOSSIERS: Final = "Details of today's actions and issues"
_REGISTER: Final = "Accountability register"
_OWED: Final = "Correspondence follow-up"
_NOTES: Final = "Notebook feedback and changes"
_PULSE: Final = "Project Pulse"
_COVERAGE: Final = "Coverage and qualifications"

#: The 13 measures of every day, by their stable keys, in the report's order.
PULSE_KEYS: Final = (
    "TBRR.rfi_outstanding",
    "TBRR.coord_open",
    "TBRR.coord_unknown",
    "TBRR.observation_records",
    "TBRG.ce_open_pending_lines",
    "TBRG.ce_open_pending_cost",
    "TBRG.ce_open_pending_revenue",
    "TBRG.prime_approved",
    "TBRG.prime_pending",
    "TBRG.commitment_approved",
    "TBRG.commitment_pending",
    "TBRG.labor_hours",
    "TBRG.worker_entries",
)
_PROJECTS: Final = {"TBRR": "Residences", "TBRG": "Golf Maintenance"}

#: The groups of the opening, in the order they are read; the first three are page 1's.
_MOST_ROWS: Final = 16
_OVER: Final = ("closed", "withdrawn")
#: The most lines for rows further on: the largest groups by name, the others in one.
_MOST_GROUPS: Final = 4
_GROUPS: Final = ("now", "actions", "replies", "team", "issues", "waiting")


@dataclass(frozen=True, slots=True)
class Coverage:
    """What the day's research covered; `gaps` are the reader's lines, worst first."""

    #: Whether the owner's own actions, the replies, and the rest are known to be complete.
    actions: bool
    replies: bool
    others: bool
    gaps: tuple[str, ...] = ()

    @property
    def complete(self) -> bool:
        return self.actions and self.replies and self.others and not self.gaps


@dataclass(frozen=True, slots=True)
class Plan:
    projection: dict[str, Any]
    #: The printed number of every obligation.
    numbers: Mapping[str, int]
    #: The tier of every open obligation.
    tiers: Mapping[str, int]
    #: The home of every obligation: its section, and whether the opening shows it by itself.
    homes: Mapping[str, tuple[str, bool]]


type Fits = Callable[[dict[str, Any]], int | str]


def _group(item: Obligation, level: int) -> str:
    if level == 0:
        return "now"
    if item.kind == "personal_action":
        return "actions"
    if item.kind == "personal_reply":
        return "replies"
    if item.kind == "external_wait":
        return "waiting"
    # A deliverable is a person's only when the person is verified.
    return "team" if item.kind == "team_action" and item.owner_basis == "verified" else "issues"


def _who(item: Obligation) -> str:
    if item.accountable is None:
        return "No owner confirmed"
    return item.accountable + ("" if item.owner_basis == "verified" else " (not verified)")


def _more(group: str) -> str:
    """The heading of a group's rows after the opening, and the target of its short lines."""
    return f"More: {_HEADINGS[group]}"


def _cited(one: Evidence) -> str:
    """The reader's citation, and that its arrival is not known when it is not."""
    return one.text if one.available_at else f"{one.text} (when it reached us is not known)"


def _when(item: Obligation, day: date) -> str:
    due, by = firm(item), governing(item)
    said = due_said(by)
    if by is not item.due:
        said += f"; {due_said(item.due)}"
    if not item.is_open:
        return said[:1].upper() + said[1:]
    if due is not None and due < day:
        return f"Overdue: {said}"
    if due == day and by is not None and by.precision in ("time", "day"):
        at = f", {by.at}" if by.at else ""
        return f"Due today{at} ({said.partition('(')[2]}"
    reason = item.intervene or item.act_today
    if reason is not None:
        step = "Verify today" if reason.verify else "Act today (recommended)"
        return f"{step}; {said}"
    return said[:1].upper() + said[1:]


def _why(item: Obligation) -> str:
    reason = item.intervene or item.act_today
    return reason.why if reason is not None else item.impact or "No effect is recorded."


def _step(item: Obligation) -> str:
    """The next step, with what is new about it today."""
    said = item.title.rstrip(".") + "."
    if item.recipient and item.recipient.casefold() not in said.casefold():
        said += f" To {item.recipient}."
    if item.blocker:
        said += f" On hold: {item.blocker}."
    return said if item.change == "unchanged" else f"{said} ({item.change})"


def _dossier(number: int, item: Obligation) -> str:
    """A heading of its own for each action: its number makes it unlike every other."""
    plain = item.title.replace('"', "").replace("[", "(").replace("]", ")").rstrip("#. ")
    return f"No. {number}: {plain}"


_COLUMNS: Final[Mapping[str, tuple[str, ...]]] = {
    "now": ("No.", "Who acts", "What is needed", "When", "Why now", "Detail"),
    "actions": ("No.", "What I do next", "When", "Why now", "Detail"),
    "replies": ("No.", "To", "What I owe", "When", "Why now", "Detail"),
    "team": ("No.", "Who", "Deliverable", "When", "Detail"),
    "issues": ("No.", "Who acts", "What is needed", "When", "Why now", "Detail"),
    "waiting": ("No.", "From", "What is awaited", "When", "Detail"),
}
_HEADINGS: Final[Mapping[str, str]] = {
    "now": "Intervene now",
    "actions": "My actions and decisions",
    "replies": "Who I owe a response to",
    "team": "What the team owes",
    "issues": "Issues to settle today",
    "waiting": "Waiting on others",
}


def _row(group: str, number: int, item: Obligation, day: date, detail: str) -> list[str]:
    step, when, why = _step(item), _when(item, day), _why(item)
    return {
        "now": [str(number), _who(item), step, when, why, detail],
        "actions": [str(number), step, when, why, detail],
        "replies": [str(number), str(item.recipient), item.title, when, why, detail],
        "team": [str(number), _who(item), step, when, detail],
        "issues": [str(number), _who(item), step, when, why, detail],
        "waiting": [str(number), _who(item), step, when, detail],
    }[group]


def _belongs(group: str, item: Obligation) -> str:
    """What the rows without room are counted under."""
    if group == "replies":
        return str(item.recipient)
    return _who(item) if group in ("team", "waiting") else item.situation


def _numbers_said(numbers: Sequence[int]) -> str:
    """`4, 7 to 9`."""
    runs: list[list[int]] = []
    for number in sorted(numbers):
        if runs and runs[-1][1] == number - 1:
            runs[-1][1] = number
        else:
            runs.append([number, number])
    said = [str(a) if a == b else f"{a} to {b}" if b > a + 1 else f"{a}, {b}" for a, b in runs]
    return ", ".join(said)


class _Day:
    def __init__(
        self,
        register: Register,
        coverage: Coverage,
        pulse: Sequence[Mapping[str, Any]],
        sections: Sequence[Mapping[str, Any]],
        *,
        near_days: int,
        works: Callable[[date], bool],
    ) -> None:
        self.day = day = date.fromisoformat(register.day)
        self.first = all(item.change == "new" for item in register.items)
        if self.first:  # nothing is new when everything is
            items = [replace(item, change="unchanged", change_said="") for item in register.items]
            register = replace(register, items=tuple(items))
        self.register, self.coverage = register, coverage
        self.pulse, self.sections = pulse, sections
        horizon = working_days_after(day, near_days, works)
        self.tiers = {
            item.id: level
            for item in register.items
            if (level := tier(item, day, horizon=horizon)) is not None
        }

        def urgency(item: Obligation) -> tuple[Any, ...]:
            level = self.tiers.get(item.id, 9)
            due = firm(item)
            group = _GROUPS.index(_group(item, level)) if level <= 1 else 0
            owner = _who(item) if level == 1 and item.kind == "team_action" else ""
            return (min(level, 9), group, owner, due or date.max, item.situation, item.id)

        self.items = sorted(register.items, key=urgency)
        self.numbers = {item.id: number for number, item in enumerate(self.items, start=1)}
        self.today: dict[str, list[Obligation]] = {group: [] for group in _GROUPS}
        for item in self.items:
            level = self.tiers.get(item.id, 9)
            if level <= 1:
                self.today[_group(item, level)].append(item)

    # ---- the opening

    def table(self, group: str, shown: Sequence[Obligation]) -> dict[str, Any]:
        rows = [
            _row(
                group,
                self.numbers[item.id],
                item,
                self.day,
                _dossier(self.numbers[item.id], item),
            )
            for item in shown
        ]
        return {
            "type": "table",
            "headers": list(_COLUMNS[group]),
            "rows": rows,
            "row_items": [item.id for item in shown],
            "placements": [f"home:{item.id}" for item in shown],
        }

    def more(self, group: str, rest: Sequence[Obligation]) -> dict[str, Any]:
        """One line for each person, recipient or situation with rows further on."""
        groups: dict[str, list[Obligation]] = {}
        for item in rest:
            groups.setdefault(_belongs(group, item), []).append(item)
        named = sorted(groups.items(), key=lambda pair: -len(pair[1]))
        if len(named) > _MOST_GROUPS:
            others = [item for _, items in named[_MOST_GROUPS - 1 :] for item in items]
            left = len(named) - _MOST_GROUPS + 1
            named = [*named[: _MOST_GROUPS - 1], (f"{left} others", others)]
        rows = []
        for name, items in named:
            late = sum((firm(item) or date.max) < self.day for item in items)
            count = f"{len(items)}, {late} overdue" if late else str(len(items))
            numbers = _numbers_said([self.numbers[item.id] for item in items])
            rows.append([name, count, numbers, _more(group)])
        return {"type": "table", "headers": ["Also today", "How many", "Nos.", "Detail"]} | {
            "rows": rows
        }

    def none(self, group: str) -> str:
        known = {"actions": self.coverage.actions, "replies": self.coverage.replies}
        what = {
            "actions": "action of yours is due or needed today",
            "replies": "response is due from you today",
            "team": "team deliverable is due or needed today",
            "issues": "other issue needs a decision today",
        }[group]
        kind = {"actions": "personal_action", "replies": "personal_reply", "team": "team_action"}
        if any(item.kind == kind.get(group) for item in self.today["now"]):
            what = f"other {what}"  # one is listed above, under what cannot wait
        if known.get(group, self.coverage.others):
            return f"No {what}, in all that was checked."
        return f"No {what} was found, but the check is not complete: this is no all-clear."

    def later(self, group: str) -> str | None:
        """The owner's own open items that are not for today: counted, never hidden."""
        kind = {"actions": "personal_action", "replies": "personal_reply"}.get(group)
        numbers = [
            self.numbers[item.id]
            for item in self.items
            if item.kind == kind and self.tiers.get(item.id, 0) >= 2
        ]
        if kind is None or not numbers:
            return None
        noun = "action" if group == "actions" else "response"
        several = f"{len(numbers)} more open {noun}{'s' if len(numbers) > 1 else ''}"
        label = "No." if len(numbers) == 1 else "Nos."
        return f"{several}, not for today: {label} {_numbers_said(numbers)}, in {_OWED}."

    def opening(self, room: Mapping[str, int], *, one_page: bool) -> list[dict[str, Any]]:
        coverage = "Checked: all six research lanes, complete."
        if self.coverage.gaps:
            more = len(self.coverage.gaps) - 1
            coverage = f"Not complete: {self.coverage.gaps[0]}"
            coverage += f" {more} more in {_COVERAGE}." if more else ""
        elif not self.coverage.complete:
            raise AccountabilityError("gap_not_said")
        first: list[dict[str, Any]] = [{"type": "text", "text": coverage}]
        second: list[dict[str, Any]] = []
        for group in _GROUPS:
            items, out = self.today[group], first if group in _GROUPS[:3] else second
            if not items and group in ("now", "waiting"):
                continue
            out.append({"type": "heading", "level": 3, "text": _HEADINGS[group]})
            if items:
                shown, rest = items[: room[group]], items[room[group] :]
                out += [self.table(group, shown)] if shown else []
                out += [self.more(group, rest)] if rest else []
            else:
                out.append({"type": "text", "text": self.none(group)})
            later = self.later(group)
            if later is not None:
                out.append({"type": "text", "text": later})
        return [
            {"title": OPENING[0], "blocks": first},
            {"title": OPENING[1], "blocks": second} | ({"continues": True} if one_page else {}),
        ]

    # ---- everything else

    def additional(self, room: Mapping[str, int]) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = []
        for group in _GROUPS:
            rest = self.today[group][room[group] :]
            if rest:
                blocks.append({"type": "heading", "level": 3, "text": _more(group)})
                blocks.append(self.table(group, rest))
        return [{"title": ADDITIONAL, "blocks": blocks}] if blocks else []

    def dossiers(self) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = []
        for item in self.items:
            if self.tiers.get(item.id, 9) > 1:
                continue
            number = self.numbers[item.id]
            due = due_said(item.due)
            rows = [
                ["Where", f"{item.project} | {item.situation} | {item.category}"],
                [
                    "Who acts",
                    _who(item) + (f"; asked by {item.requester}" if item.requester else ""),
                ],
                ["When", _when(item, self.day)],
                ["Date and its basis", f"{due}: {item.due.evidence}" if item.due else due],
                *(
                    ["Date the others hold", f"{due_said(d)}: {d.evidence}"]
                    for d in (item.other_due,)
                    if d is not None
                ),
                *(
                    ["Earlier date", f"{due_said(d)}: {d.evidence}"]
                    for d in item.earlier_dues
                    if d != item.other_due
                ),
                ["Why now", _why(item)],
                ["Done when", item.done_when],
            ]
            reason = item.intervene or item.act_today
            optional = [
                ("For", item.recipient),
                ("Follow-up by", item.chaser),
                ("What it rests on", reason.evidence if reason else None),
                ("Effect", item.impact if item.impact != _why(item) else None),
                ("On hold", item.blocker),
                ("Decided only by", item.controlling_record),
                ("Changed today", item.change_said),
            ]
            rows += [[name, said] for name, said in optional if said]
            blocks.append(
                {
                    "type": "heading",
                    "level": 3,
                    "text": _dossier(number, item),
                    "item": item.id,
                }
            )
            blocks.append(
                {"type": "table", "headers": ["Point", "What is known"], "rows": rows}
                | {"item": item.id}
            )
            blocks += [{"type": "text", "text": fact, "item": item.id} for fact in item.facts]
            blocks += [
                {"type": "source", "text": f"{_cited(one)} ({_BASIS[one.basis]})", "item": item.id}
                for one in item.evidence
            ]
            if item.history:
                said = [
                    f"{date.fromisoformat(s.day):%b} {date.fromisoformat(s.day).day}: {s.said}"
                    for s in item.history
                ]
                blocks.append({"type": "list", "items": said, "item": item.id})
        if not blocks:
            blocks = [{"type": "text", "text": "Nothing is due or needed today."}]
        return [{"title": _DOSSIERS, "blocks": blocks}]

    def register_section(self) -> dict[str, Any]:
        """Every obligation, by who acts; closed ones that changed today too."""
        names = {
            "personal_action": "My actions",
            "personal_reply": "My responses",
            "team_action": "Team",
            "external_wait": "Waiting on others",
            "verification": "To verify",
        }
        blocks: list[dict[str, Any]] = [
            {"type": "text", "text": "Every obligation known, with the numbers used above."}
        ]
        # Closed on an earlier day: kept in the register, counted here, and not printed again.
        shown = [i for i in self.items if i.state not in _OVER or i.change != "unchanged"]
        over = len(self.items) - len(shown)
        if over:
            said = f"{over} more, closed or dropped on an earlier day, stay in My PA's register."
            blocks.append({"type": "text", "text": said})
        shown_at_home = {item.id for group in self.today.values() for item in group}
        for kind, name in names.items():
            items = [item for item in shown if item.kind == kind]
            if not items:
                continue
            blocks.append({"type": "heading", "level": 3, "text": f"Register: {name}"})
            blocks.append(
                {
                    "type": "table",
                    "headers": ["No.", "What and who", "When", "Status", "Latest evidence"],
                    "rows": [
                        [
                            str(self.numbers[item.id]),
                            f"{item.title.rstrip('.')}. {_who(item)}. {item.project}.",
                            _when(item, self.day),
                            _status(item),
                            _cited(latest_evidence(item)),
                        ]
                        for item in items
                    ],
                    "row_items": [item.id for item in items],
                    "placements": [
                        f"home:{item.id}" for item in items if item.id not in shown_at_home
                    ],
                }
            )
        return {"title": _REGISTER, "blocks": blocks}

    def owed(self) -> dict[str, Any]:
        """Everything the owner owes, for today or not, dated or not."""
        blocks: list[dict[str, Any]] = []
        for group, kind, title in (
            ("replies", "personal_reply", "Replies you owe"),
            ("actions", "personal_action", "Actions you owe"),
        ):
            items = [item for item in self.items if item.kind == kind and item.is_open]
            known = self.coverage.replies if group == "replies" else self.coverage.actions
            count = f"{len(items)} open" if items else "none found"
            blocks.append({"type": "heading", "level": 3, "text": f"{title}: {count}"})
            if not known:
                said = "The check is not complete; there may be more."
                blocks.append({"type": "text", "text": said})
            if items:
                blocks.append(
                    {
                        "type": "table",
                        "headers": ["No.", "For", "What is owed", "When", "Evidence"],
                        "rows": [
                            [
                                str(self.numbers[item.id]),
                                item.recipient or item.requester or "Nobody named",
                                item.title,
                                _when(item, self.day),
                                _cited(latest_evidence(item)),
                            ]
                            for item in items
                        ],
                        "row_items": [item.id for item in items],
                    }
                )
        return {"title": _OWED, "blocks": blocks}

    def notes(self) -> dict[str, Any]:
        blocks: list[dict[str, Any]] = []
        asked = self.register.asked
        told = [one for one in self.register.outcomes if one.result != "clarify"]
        if asked:
            blocks.append({"type": "heading", "level": 3, "text": "Notes that need your answer"})
            blocks.append(self._notes(asked, "Question"))
        if told:
            blocks.append({"type": "heading", "level": 3, "text": "What your notes changed"})
            blocks.append(self._notes(told, "What was done"))
        changed = [item for item in self.items if item.change != "unchanged"]
        if changed:
            blocks.append({"type": "heading", "level": 3, "text": "Changes since the last report"})
            blocks.append(
                {
                    "type": "table",
                    "headers": ["No.", "Action", "Change", "What changed"],
                    "rows": [
                        [str(self.numbers[i.id]), i.title, i.change, i.change_said] for i in changed
                    ],
                    "row_items": [item.id for item in changed],
                }
            )
        if self.register.next_day:
            count = len(self.register.next_day)
            blocks.append(
                {
                    "type": "text",
                    "text": f"{count} found after today's cutoff; checked in the next report.",
                }
            )
        if self.register.not_taken_up:
            count = len(self.register.not_taken_up)
            said = f"{count} found after the last report's cutoff; not taken up again today."
            blocks.append({"type": "text", "text": said})
        if self.first:
            blocks.append({"type": "text", "text": "The first report with this register."})
        elif not blocks:
            blocks = [{"type": "text", "text": "No new handwriting, and nothing changed."}]
        return {"title": _NOTES, "blocks": blocks}

    def _notes(self, outcomes: Sequence[Outcome], last: str) -> dict[str, Any]:
        rows = []
        for one in outcomes:
            written = date.fromisoformat(one.note.operating_date)
            number = self.numbers.get(one.obligation or "")
            rows.append(
                [
                    f"{written:%b} {written.day}, "
                    + (f"page {one.note.page}" if one.note.page > 0 else "an added page"),
                    printable(one.note.text),
                    f"No. {number}" if number else "None",
                    one.said,
                ]
            )
        return {
            "type": "table",
            "headers": ["Notebook", "What you wrote", "Action", last],
            "rows": rows,
            "row_items": [
                one.obligation if one.obligation in self.numbers else None for one in outcomes
            ],
        }

    def pulse_section(self) -> dict[str, Any]:
        if [one.get("key") for one in self.pulse] != list(PULSE_KEYS):
            raise AccountabilityError("not_the_13_measures")
        blocks: list[dict[str, Any]] = []
        for code, name in _PROJECTS.items():
            rows = [_measure(one) for one in self.pulse if str(one["key"]).startswith(f"{code}.")]
            keys = [
                f"pulse:{one['key']}" for one in self.pulse if one["key"].startswith(f"{code}.")
            ]
            blocks.append({"type": "heading", "level": 3, "text": f"{_PULSE}: {name}"})
            blocks.append(
                {
                    "type": "table",
                    "headers": ["Measure", "Value", "Change", "As of", "Basis and driver"],
                    "rows": rows,
                    "right": ["Value"],
                    "placements": keys,
                }
            )
        return {"title": _PULSE, "blocks": blocks}

    def coverage_section(self, threads: Mapping[str, int], lanes: Mapping[str, int]) -> Any:  # noqa: ANN401
        gaps = self.coverage.gaps
        blocks: list[dict[str, Any]] = [{"type": "text", "text": gap} for gap in gaps]
        if not gaps:
            blocks.append({"type": "text", "text": "No gap that changes an answer above."})
        blocks.append({"type": "heading", "level": 3, "text": "Mail threads by class"})
        rows = [[name[:1].upper() + name[1:], str(count)] for name, count in threads.items()]
        blocks.append(
            {
                "type": "table",
                "headers": ["Class", "Threads"],
                "rows": [*rows, ["All", str(sum(threads.values()))]],
                "right": ["Threads"],
            }
        )
        blocks.append({"type": "heading", "level": 3, "text": "Items examined by lane"})
        rows = [[_lane(name), str(count)] for name, count in lanes.items()]
        blocks.append(
            {
                "type": "table",
                "headers": ["Lane", "Items"],
                "rows": rows,
                "right": ["Items"],
            }
        )
        return {"title": _COVERAGE, "blocks": blocks}

    def topics(self) -> list[dict[str, str]]:
        def count(items: Sequence[Obligation], known: bool) -> str:
            late = sum((firm(item) or date.max) < self.day for item in items)
            if not items:
                return "None today" if known else "None found; check not complete"
            said = f"{len(items)} today" + (f", {late} overdue" if late else "")
            return said if known else f"{said}; check not complete"

        now, cover = self.today["now"], self.coverage
        mine = [i for i in now if i.kind == "personal_action"] + self.today["actions"]
        replies = [i for i in now if i.kind == "personal_reply"] + self.today["replies"]
        team = [i for i in now if i.kind == "team_action"] + self.today["team"]
        settle = len(now) + len(self.today["issues"])
        issues = f"{len(now)} now, {settle - len(now)} to settle" if settle else "None today"
        said = {
            "My actions": count(mine, cover.actions),
            "Replies I owe": count(replies, cover.replies),
            "Team": count(team, cover.others),
            "Issues": issues if cover.others else f"{issues}; check not complete",
        }
        return [{"title": t, "summary": said[t], "section": s} for t, s in TOPICS.items()]


_BASIS: Final = {
    "record": "record",
    "corroborated": "confirmed by another source",
    "owner_reported": "reported by you",
    "owner_directed": "your instruction",
    "suggested": "suggested, not confirmed",
}


def _lane(name: str) -> str:
    return name.replace("_", " ").capitalize()


def _status(item: Obligation) -> str:
    said = {
        "owner_reported_done": "You reported it done",
        "withdrawn": "You no longer need it",
    }.get(item.state, item.state.capitalize())
    if item.closure is not None:
        return f"{said}: {item.closure.evidence}"
    if item.blocker:
        return f"{said}: {item.blocker}"
    return f"{said}. {item.change_said}" if item.change_said else said


def _amount(value: Decimal, unit: str) -> str:
    said = f"{abs(value):,f}"
    sign = "-" if value < 0 else ""
    return f"{sign}${said}" if unit == "USD" else f"{sign}{said}"


def _measure(one: Mapping[str, Any]) -> list[str]:
    """One of the 13, with its own digits; a change only between comparable values."""
    if set(one) != {"key", "label", "unit", "value", "as_of", "prior", "basis"}:
        raise AccountabilityError("wrong_fields", str(one.get("key")))
    unit, prior = str(one["unit"]), one["prior"]
    try:
        value = None if one["value"] is None else Decimal(one["value"])
        before = None if prior is None else Decimal(prior["value"])
    except (InvalidOperation, KeyError, TypeError):
        raise AccountabilityError("bad_number", str(one["key"])) from None
    if (value is None) != (one["as_of"] is None):
        raise AccountabilityError("value_without_its_date", str(one["key"]))
    change = "Not comparable"
    if value is not None and before is not None and prior is not None:
        moved = value - before
        plus = "+" if moved > 0 else ""
        change = f"{plus}{_amount(moved, unit)} since {prior['as_of']}"
        if before:
            share = (moved / abs(before) * 100).quantize(Decimal("0.1"))
            change += f" ({'+' if share > 0 else ''}{share}%)"
    said = "Unknown" if value is None else _amount(value, unit)
    label = f"{one['label']} ({unit})"
    return [label, said, change, one["as_of"] or "No date", str(one["basis"])]


def plan(
    register: Register,
    *,
    coverage: Coverage,
    threads: Mapping[str, int],
    lanes: Mapping[str, int],
    pulse: Sequence[Mapping[str, Any]],
    sections: Sequence[Mapping[str, Any]],
    near_days: int,
    works: Callable[[date], bool],
    fits: Fits,
) -> Plan:
    """The projection of `register`; `sections` are the lanes' other findings, in order.

    `fits` draws a projection: the pages of its opening, or the section that is too long.
    """
    made = _Day(register, coverage, pulse, sections, near_days=near_days, works=works)
    topics = made.topics()

    def projection(opening: list[dict[str, Any]], rest: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "schema": PROJECTION_SCHEMA,
            "operating_date": register.day,
            "topics": topics,
            "sections": opening + rest,
        }

    def tried(room: Mapping[str, int], *, one_page: bool) -> int | str:
        # Only the headings that the opening points at: the rest has no part in its size.
        targets = [
            {"type": "heading", "level": 3, "text": _dossier(made.numbers[item.id], item)}
            for group, items in made.today.items()
            for item in items[: room[group]]
        ]
        targets += [
            {"type": "heading", "level": 3, "text": _more(group)}
            for group, items in made.today.items()
            if len(items) > room[group]
        ]
        rest = [{"title": ADDITIONAL, "blocks": [*targets, {"type": "text", "text": "Rest."}]}]
        return fits(projection(made.opening(room, one_page=one_page), rest))

    # No page holds more rows of one kind than this, so none is drawn to find that out.
    room = {
        group: len(items) if group == "now" else min(len(items), _MOST_ROWS)
        for group, items in made.today.items()
    }
    one_page = tried(room, one_page=True) == 1
    while not one_page and isinstance(long := tried(room, one_page=False), str):
        groups = _GROUPS[1:3] if long == OPENING[0] else _GROUPS[3:]
        most = max(groups, key=lambda group: room[group])
        if room[most] == 0:
            raise AccountabilityError("opening_does_not_fit", long)
        room[most] -= 1
        # One row left out would stand as a group of one: no shorter, and less said.
        if len(made.today[most]) - room[most] == 1 and room[most]:
            room[most] -= 1
    # Taking rows from the fullest group can leave space: the most urgent rows take it back.
    for group in _GROUPS[1:]:
        while room[group] < min(len(made.today[group]), _MOST_ROWS):
            left = len(made.today[group]) - room[group]
            more = room | {group: room[group] + (2 if left == 2 else 1)}
            if isinstance(tried(more, one_page=False), str):
                break
            room = more
    rest = [
        *made.additional(room),
        *made.dossiers(),
        made.register_section(),
        made.owed(),
        made.pulse_section(),
        *(dict(section) for section in sections),
        made.notes(),
        made.coverage_section(threads, lanes),
    ]
    homes: dict[str, tuple[str, bool]] = {item.id: (_REGISTER, False) for item in made.items}
    for group, items in made.today.items():
        section = OPENING[0] if group in _GROUPS[:3] else OPENING[1]
        for at, item in enumerate(items):
            shown = at < room[group]
            homes[item.id] = (section if shown else ADDITIONAL, shown)
    opening = made.opening(room, one_page=one_page)
    return Plan(projection(opening, rest), made.numbers, made.tiers, homes)

"""Whether the day's one notebook says what its research allows, before READY counts.

Pure. The producer made the notebook's text from the synthesis. This compares that text with
the day's own decision (`daily_qualification.decide`, made again from the same files): the
synthesis's document before the page is planned (`check_findings`), the finished page after it
(`check_notebook`). It also compares the registers with what My PA committed, and the
producer's own look with the very notebook that was made. One fault means **BLOCKED**: no
READY of either kind.

What a sentence says is not compared with its source: that is the synthesis's own work, and
the producer's when it reads the pages.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Final

from my_pa.domain.reports.daily_brief import DailyBriefHold, strict_json
from my_pa.domain.reports.daily_opening import (
    ACTION_SECTIONS,
    OWN_SECTIONS,
    UNDATED,
    is_undated_count,
)
from my_pa.domain.reports.daily_qualification import Decision, Disposition

__all__ = ["STATUS", "check_commits", "check_findings", "check_notebook", "check_qa"]

STATUS: Final = {
    Disposition.QUALIFIED: "READY",
    Disposition.LIMITED: "READY_WITH_LIMITATIONS",
}
#: What a limited briefing never says; "this is no all-clear" says the opposite. A list of
#: words cannot be complete: the producer reads the pages for the rest.
_ALL_CLEAR: Final = re.compile(
    r"\b(?:nothing (?:else )?(?:is )?(?:owed|open|outstanding|due)|you owe nothing"
    r"|no (?:open |outstanding )?(?:replies|actions|responses|items) (?:are )?(?:owed|open|left)"
    r"|no (?:open|outstanding) (?:replies|actions|responses|items)"
    r"|(?<!\bno )(?<!\bnot an )all[ -]clear|fully complete|all sources (?:are )?complete"
    r"|everything (?:was|is|has been) (?:checked|read|complete|done))\b",
    re.IGNORECASE,
)
#: An action that the owner's own handwriting made: the tool gives it this id, nobody else.
_BY_NOTE: Final = re.compile(r"NB-[0-9a-f]{12}")
_MONTHS: Final = (
    "jan",
    "feb",
    "mar",
    "apr",
    "may",
    "jun",
    "jul",
    "aug",
    "sep",
    "oct",
    "nov",
    "dec",
)
_DATE: Final = re.compile(
    r"\b(?:(?P<iso>\d{4}-\d\d-\d\d)|(?P<month>[a-z]{3})[a-z]*\.? (?P<day>\d{1,2})"
    r"(?:, (?P<year>\d{4}))?)\b",
    re.IGNORECASE,
)
_NUMBER: Final = re.compile(r"[-\u2212(]?\$?\d[\d,]*(?:\.\d+)?")


def _plain(text: str) -> str:
    return " ".join(text.replace("\u00ad", "").replace("\u2019", "'").split())


def _numbers(text: str) -> set[Decimal]:
    found = set()
    for token in _NUMBER.findall(text):
        digits = token.replace(",", "").replace("$", "").replace("\u2212", "-").replace("(", "-")
        try:
            found.add(Decimal(digits))
        except InvalidOperation:  # pragma: no cover - the pattern gives numbers only
            continue
    return found


def _left_out(text: str, decision: Decision, case: Mapping[str, Any]) -> list[str]:
    """What the decision left out is not shown. An obligation that was open before is: only
    today's check of it is left out, and the register carries it on, as not checked again."""
    used = {_plain(item["title"]) for item in decision.included}
    return [
        f"left_out_item_shown:{item['id']}"
        for item in case["items"]
        if item["id"] in decision.excluded
        and decision.earlier.get(item["id"], "over") == "over"
        and _plain(item["title"]) not in used
        and _plain(item["title"]) in text
    ]


def _says_day(text: str, day: date, today: date) -> bool:
    """Whether `text` gives this very day; a day of long ago needs its year."""
    for found in _DATE.finditer(text):
        if found["iso"] is not None:
            if found["iso"] == day.isoformat():
                return True
            continue
        month = found["month"].casefold()
        if (month, int(found["day"])) != (_MONTHS[day.month - 1], day.day):
            continue
        if int(found["year"]) == day.year if found["year"] else (today - day).days < _NEAR:
            return True
    return False


#: From this many days on, a date without its year could be read as another year's.
_NEAR: Final = 300


def _keyed_measures(decision: Decision, projection: Mapping[str, Any], today: date) -> list[str]:
    """Each measure's own row in the projection: its value, or why it has none."""
    rows: dict[str, list[str]] = {}
    for section in projection["sections"]:
        for block in section["blocks"]:
            keys = block.get("placements", ()) if block["type"] == "table" else ()
            rows |= {k: row for k, row in zip(keys, block.get("rows", ()), strict=False) if row}
    faults = []
    for one in decision.metrics:
        row = rows.get(f"pulse:{one['key']}", [])
        row = [*row, *[""] * (4 - len(row))]
        if one["state"] == "reported":
            shown = _numbers(row[1]) == {Decimal(one["value"])}
        else:
            told = _plain(" ".join(row)).casefold()
            shown = not _numbers(row[1]) and _plain(one["reason"]).casefold() in told
        if not shown:
            faults.append(f"measure_not_shown:{one['key']}")
        elif one["state"] == "reported" and not _says_day(
            row[3], date.fromisoformat(one["as_of"]), today
        ):
            faults.append(f"measure_date:{one['key']}")
        elif f"pulse:{one['key']}" in decision.undated and UNDATED not in " ".join(row):
            faults.append(f"arrival_not_marked:{one['key']}")
    return faults


def _blocks(sections: Sequence[Mapping[str, Any]]) -> Iterator[Mapping[str, Any]]:
    for section in sections:
        yield from section["blocks"]


def _shown(projection: Mapping[str, Any]) -> set[str]:
    """Every action, issue and finding that some place of the notebook shows, by its id."""
    names: set[str] = set()
    for block in _blocks(projection["sections"]):
        names |= {name for name in (block.get("item"), *block.get("row_items", ())) if name}
        for place in block.get("placements", ()):
            if not place.startswith("pulse:"):
                names.add(place.removeprefix("home:"))
    return names


def _arrival(decision: Decision, projection: Mapping[str, Any], text: str) -> list[str]:
    """Each finding of unknown arrival has its mark, and page 1 says how many there are."""
    if not decision.undated:
        return []
    faults = []
    for name, title in decision.undated.items():
        said = _plain(title)
        marks = (f"{said} ({UNDATED})", f"{UNDATED.capitalize()}: {said.rstrip('.')}.")
        if not name.startswith("pulse:") and not any(mark in text for mark in marks):
            faults.append(f"arrival_not_marked:{name}")
    count = [one for one in decision.limitations if is_undated_count(one)]
    first = _plain(" ".join(str(b.get("text", "")) for b in projection["sections"][0]["blocks"]))
    if not count or any(_plain(one) not in first for one in count):
        faults.append("arrival_not_counted")
    return faults


def _bare(text: str) -> str:
    """As a heading writes a title: without quotes, and with round brackets only."""
    return _plain(text).replace('"', "").replace("[", "(").replace("]", ")")


def _own_words(projection: Mapping[str, Any]) -> Iterator[str]:
    """The sentences that the briefing itself makes: page 1, the free findings, the measures and
    the coverage. What belongs to one action is that action's own: its evidence, its condition
    or its reason may say that something is complete and gives no all-clear for the day. That
    holds in the sections that the tool itself writes: in one of the synthesis's every word is
    looked at. The owner's words are repeated as they were written."""
    for topic in projection.get("topics", ()):
        yield str(topic.get("summary", ""))
    for section in projection["sections"]:
        yield str(section.get("title", ""))
        ours = section.get("title") in ACTION_SECTIONS
        for block in section["blocks"]:
            if ours and (block.get("item") or "row_items" in block or block["type"] == "source"):
                continue
            yield from (str(block[name]) for name in ("title", "text") if name in block)
            yield from (str(one) for one in block.get("items", ()))
            headers = block.get("headers", ())
            # A person's or a situation's name; or what the owner wrote.
            named = 0 if ours and "Also today" in headers else None
            if ours and "What you wrote" in headers:
                named = headers.index("What you wrote")
            for row in block.get("rows", ()):
                yield from (str(cell) for at, cell in enumerate(row) if at != named)


def _said_by_us(decision: Decision, projection: Mapping[str, Any]) -> str:
    """The briefing's own words without the decided titles: "send the all-clear letter" gives
    no all-clear."""
    said = _bare(" | ".join(_own_words(projection)))
    titles = {_bare(item["title"]) for item in decision.included}
    titles |= {_bare(title) for title in decision.register_titles}
    for title in sorted(titles, key=len, reverse=True):
        said = said.replace(title.rstrip("#. "), " | ")
    return said


def check_notebook(
    decision: Decision,
    case: Mapping[str, Any],
    projection: Mapping[str, Any],
    texts: Sequence[str],
) -> None:
    """The one notebook shows what the decision kept, all of it and nothing else.

    `projection` gives the measures and every action by key, and `texts` are the body's own, in
    order. The limitations themselves are `check_placed`'s, and the first page's words the
    layout's. An earlier item that nobody proposed today is carried by the register, and an
    action of the owner's own handwriting has its own kind of id: both may be there.
    """
    if decision.disposition is Disposition.BLOCKED:
        raise DailyBriefHold("blocked_by_the_decision")
    text = _plain(" ".join(texts))
    used = {item["id"] for item in decision.included}
    faults = [
        f"not_decided:{name}"
        for name in sorted(_shown(projection) - used - set(decision.earlier))
        if not _BY_NOTE.fullmatch(name)
    ]
    faults += [
        f"item_missing:{item['id']}"
        for item in decision.included
        if _plain(item["title"]) not in text
    ]
    faults += _left_out(text, decision, case)
    faults += _arrival(decision, projection, text)
    if decision.disposition is Disposition.LIMITED:
        if _ALL_CLEAR.search(_said_by_us(decision, projection)):
            faults.append("all_clear")
    elif any(
        str(block.get("text", "")).startswith("Not complete:")
        for block in projection["sections"][0]["blocks"]
    ):
        # Page 1 speaks of a gap that the case does not know: one of the two is wrong.
        faults.append("gap_not_in_the_case")
    faults += _keyed_measures(decision, projection, date.fromisoformat(case["operating_date"]))
    if faults:
        raise DailyBriefHold(faults[0])


_OWED: Final = {"personal_reply": "reply", "personal_action": "action"}
_OTHERS_OWE: Final = {"team_action": "team", "external_wait": "waiting"}
#: What the page calls a decision or a risk, the case calls so too, or an open issue or change.
_NAMED: Final = {"Decision": "decision", "Risk": "risk"}


def _kind_differs(item: Mapping[str, Any], one: Mapping[str, Any]) -> bool:
    named = _NAMED.get(one["category"])
    kinds = (named, "open_issue", "change") if named else ("action", "open_issue", "change")
    others = _OTHERS_OWE.get(one["kind"])
    waits = item["owed"] in _OTHERS_OWE.values() and others is not None and item["owed"] != others
    return item["kind"] not in kinds or waits


def check_findings(decision: Decision, said: Mapping[str, Any], *, register_sha256: str) -> None:
    """What the synthesis wants printed is what was decided, item by item.

    `said` is its own document, whose shape `next_day` checks, and `register_sha256` the
    digest of the earlier register that the day is planned on.
    """
    if decision.disposition is Disposition.BLOCKED:
        raise DailyBriefHold("blocked_by_the_decision")
    faults: list[str] = []
    if register_sha256 != decision.register_sha256:
        faults.append("another_earlier_register")
    items = {item["id"]: item for item in decision.included}
    sent = {one["id"]: one for one in said["proposals"]}
    for name, one in sent.items():
        if (item := items.get(name)) is None:
            faults.append(f"not_decided:{name}")
            continue
        if _plain(one["title"]) != _plain(item["title"]):
            faults.append(f"title_differs:{name}")
        if item["lane"] not in {evidence["lane"] for evidence in one["evidence"]}:
            faults.append(f"lane_differs:{name}")
        basis = one.get("owner_basis", "unknown")
        if (one.get("accountable"), basis) != (item["owner"], item["owner_basis"]):
            faults.append(f"owner_differs:{name}")
        owed = _OWED.get(one["kind"])
        if owed != (item["owed"] if item["owed"] in _OWED.values() else None) or (
            owed is not None and item["owner"] != said["owner"]
        ):
            faults.append(f"owed_differs:{name}")
        due = one.get("due")
        if (due["day"] if isinstance(due, dict) else due) != item["due"]:
            faults.append(f"due_differs:{name}")
        if _kind_differs(item, one):
            faults.append(f"kind_differs:{name}")
        # An item that was open before is closed in both, or in neither. What an earlier day
        # closed ("over") is not in the case.
        before = decision.earlier.get(name, "over")
        if before != "over" and (before == "closed") != (one.get("state") == "closed"):
            faults.append(f"state_differs:{name}")
    faults += [
        f"decided_and_not_sent:{name}"
        for name, item in items.items()
        if name not in sent
        and (
            item["owed"] in _OWED.values()
            or decision.earlier.get(name) in ("open_checked", "closed")
        )
    ]
    for section in said["sections"]:
        if _plain(str(section["title"])).casefold() in {one.casefold() for one in OWN_SECTIONS}:
            faults.append(f"section_name_taken:{section['title']}")
        places = [place for block in section["blocks"] for place in block.get("placements", ())]
        faults += [f"not_decided:{place}" for place in places if place not in items]
        # A sentence or a source line belongs to the finding beside it; the rest names its own.
        if not places or any(
            not block.get("placements") and block["type"] not in ("heading", "text", "source")
            for block in section["blocks"]
        ):
            faults.append(f"finding_without_its_item:{section['title']}")
    if faults:
        raise DailyBriefHold(faults[0])


def check_commits(
    heads: Mapping[str, str],
    named: Mapping[str, Mapping[str, Any]],
    commits: Mapping[str, Mapping[str, Any]],
) -> None:
    """Each register moved from the very version that the day was made on, or not at all.

    `heads` are the version ids the decision was made on and `named` the references that the
    manifest will hold. `commits` has for each register `before`, the id and number of the
    version that was read, and `answer`, what `reports.update` said, or `None` when nothing
    was to be saved. My PA itself refuses an update whose `expected_version` is not the head.
    """
    for name, ref in named.items():
        said = commits.get(name) or {}
        before, answer = said.get("before") or {}, said.get("answer")
        if before.get("version_id") is None or before["version_id"] != heads.get(name):
            raise DailyBriefHold(f"register_moved:{name}")
        now = before if answer is None else answer
        right = all(now.get(key) == ref[key] for key in ("version_id", "version_number"))
        if answer is not None:
            receipt = answer.get("receipt") or {}
            step = {"applied": 1, "no_op": 0}.get(answer.get("outcome"), -1)
            right = (
                right
                and answer.get("report_id") == ref["report_id"]
                and receipt.get("expected_version") == before.get("version_number")
                and answer["version_number"] == before["version_number"] + step
                and (answer["version_id"] == before["version_id"]) == (step == 0)
            )
        if not right:
            raise DailyBriefHold(f"register_moved:{name}")


def check_qa(data: bytes, *, day: date, run_id: str, notebook_sha256: str, pages: int) -> None:
    """The producer looked at every page of this very notebook, and says so."""
    said = strict_json(data, "qa_unreadable")
    if not isinstance(said, dict) or said.get("status") != "PASS":
        raise DailyBriefHold("qa_not_passed")
    right = {
        "operating_date": day.isoformat(),
        "run_id": run_id,
        "notebook_sha256": notebook_sha256,
        "pages_looked_at": list(range(1, pages + 1)),
    }
    if any(said.get(name) != value for name, value in right.items()):
        raise DailyBriefHold("qa_of_another_notebook")

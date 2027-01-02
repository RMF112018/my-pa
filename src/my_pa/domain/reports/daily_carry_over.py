"""The action list of the pipeline before contract R06, once, as the notebook's first register.

Pure. The earlier list (`schema_version` 1.0) has no field for much that the register needs:
what proves an action done, who set a date, what kind of proof closed it. That is said as not
stated and never filled in. Nothing is dropped: every action keeps its id, and one that cannot
be carried over stops the whole list and is named. The list itself is not changed; My PA keeps
its versions.

What each action lacked is in the second result, for whoever checks the first day.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Final, NoReturn
from zoneinfo import ZoneInfo

from my_pa.domain.common.citation import misworded_email
from my_pa.domain.meeting.notebook import readable_source_tags
from my_pa.domain.reports.daily_accountability import (
    EARLIER_LIST,
    AccountabilityError,
    Closure,
    Due,
    Evidence,
    Obligation,
    Reason,
    Register,
    Step,
    read_register,
    register_document,
)
from my_pa.domain.reports.daily_feedback import printable

__all__ = ["CARRY_OVER_SCHEMA", "carry_over"]

CARRY_OVER_SCHEMA: Final = "tbr-daily-register-carry-over/1.0"
_ZONE: Final = ZoneInfo("America/New_York")
_TOP: Final = frozenset(
    (
        "actions",
        "as_of",
        "last_successful_run",
        "next_action_number",
        "pending_run",
        "project_scope",
        "register_key",
        "schema_version",
        "source",
        "state",
    )
)
_NEEDED: Final = frozenset({"action_id", "project_id", "required_action", "status"})
_ACTION: Final = _NEEDED | frozenset(
    (
        "candidate_kind",
        "closure_evidence",
        "current_disposition",
        "current_prior_status",
        "due_date",
        "first_identified",
        "first_reported",
        "history",
        "last_checked_at",
        "last_meaningful_progress",
        "last_reported",
        "last_verified_at",
        "latest_evidence",
        "native_refs",
        "owner_as_reported_or_proposed",
        "ownership_verification",
        "priority",
        "timing_as_reported_or_recommended",
        "verification_gap",
        # On a few actions only.
        "closure_scope",
        "related_action_ids",
        "supersession",
    )
)
#: The statuses that the earlier workflow names, and what each is here.
_STATES: Final = {
    "identified": "open",
    "assigned": "open",
    "in_progress": "open",
    "waiting": "waiting",
    "blocked": "blocked",
    "pending_verification": "unclear",
    "closed": "closed",
    "superseded": "closed",
}
_CATEGORIES: Final = {
    "commitment": "Action",
    "request": "Action",
    "decision": "Decision",
    "recommendation": "Action",
    "observer": "Monitor",
    # Taken over by the list itself, from the trial before it.
    "pilot_prior_action": "Action",
    None: "Action",
}
_DATES: Final = ("operating_date", "date", "day", "at", "as_of", "reported_at", "timestamp")
#: What a source of the list says of itself. Its version, address and digests are for machines.
_SOURCE: Final = frozenset(
    [
        "at",
        "href",
        "locator",
        "reference",
        "sha256",
        "status",
        "transcript_sha256",
        "type",
        "version",
    ]
)
#: What the earlier list itself calls minor waits in the register; all else that is open is shown.
_MINOR: Final = frozenset({"p2", "p3", "p4"})
_LEFT: Final = (
    *("native_refs", "current_prior_status", "first_identified", "first_reported"),
    *("last_reported", "last_checked_at", "last_verified_at"),
)
#: The fields of `supersession` that name what took an action's place.
_BY: Final = ("by", "superseded_by", "replaced_by", "successor_action_id")
_REPLACED_BY: Final = re.compile(r"\b(?:superseded|replaced)\s+by\s+(?:action\s+)?", re.I)
#: Before those words in the same sentence, they say no such thing.
_DOUBT: Final = re.compile(
    r"n't\b|\b(?:not|never|no|nor|neither|if|unless|until|may|might|could|would|should|whether)\b",
    re.I,
)
#: What a closing proof says when it is none. A list of words: whoever checks the first day
#: reads the closed ones. An action opened by mistake is looked at; one closed by mistake is lost.
_NO_PROOF: Final = re.compile(
    r"^\W*(?:none|no|nothing|n/?a|not applicable|unknown|pending|missing|tb[cd]|open)\W*$"
    r"|\b(?:no|not|without|lacks|lacking|missing|absent|awaiting|pending|never|nothing|unable to"
    r"|cannot|could not)\b[^.;]{0,40}\b(?:proof|proven|evidence|confirm\w*|verif\w*|closure"
    r"|closed|found|find|stated|available|record\w*|document\w*|received|located|provided"
    r"|supplied|seen|shown)\b"
    r"|\b(?:proof|evidence|confirmation|verification|closure|record)\b[^.;]{0,30}"
    r"\b(?:missing|pending|outstanding|lacking|absent|awaited|unavailable|unknown|none|needed)\b",
    re.IGNORECASE,
)
#: The latest sources of each action that the notebook repeats.
_SOURCES: Final = 3
_TITLE: Final = 140
_OWNER: Final = 80
_LONG: Final = 600
#: With the prefix of an id, whatever its kind: `prser_` is none that the citations know.
_DIGEST: Final = re.compile(
    r"\b(?:[a-z]{2,12}_)?[0-9a-f]{32,}\b"
    # The id of a shared file: capitals and digits in one long word.
    r"|\b(?=[A-Z]*[0-9])(?=[0-9]*[A-Z])[0-9A-Z]{26,}\b"
)
_MOMENT: Final = re.compile(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d")


def _refuse(code: str, where: str = "") -> NoReturn:
    raise AccountabilityError(code, where)


def _plain(value: object) -> str:
    """Words for the reader: ids and digests go, marks become plain signs. Empty when none is
    left."""
    text = printable(_DIGEST.sub("", readable_source_tags(" ".join(str(value).split()))))
    text = " ".join(re.sub(r"\(\s*\)", "", readable_source_tags(text)).split()).strip(" ;,|")
    return text if any(one.isalnum() for one in text) and text != "a mark" else ""


def _cut(text: str, most: int) -> str:
    if len(text) <= most:
        return text
    return text[:most].rpartition(" ")[0].rstrip(" ,;:.") + " ..."


def _words(value: object, where: str) -> list[str]:
    """The texts in a value of one, several or named texts; anything deeper is refused."""
    if value is None:
        return []
    if isinstance(value, str | int | float) and not isinstance(value, bool):
        return [text] if (text := _plain(value)) else []
    if isinstance(value, Mapping):
        said = []
        for name, one in value.items():
            if isinstance(one, Mapping | list):
                _refuse("form_not_known", where)
            label = f"{_plain(name)}: " if name else ""
            said += [f"{label}{text}" for text in _words(one, where)]
        return ["; ".join(said)] if said else []
    if isinstance(value, list):
        return [text for one in value for text in _words(one, where)]
    _refuse("form_not_known", where)


def _sources(value: object, where: str) -> tuple[list[tuple[str, str]], bool]:
    """Each source of the list as its day and its words, in the order of those days; and
    whether one of them has no words that a reader could use."""
    found, bare = [], False
    for one in value if isinstance(value, list) else [] if value is None else [value]:
        if not isinstance(one, Mapping):
            plain = _words(one, where)
            found += [("", text) for text in plain]
            bare = bare or not plain
            continue
        if set(one) - _SOURCE:
            _refuse("source_fields", where)
        told = [_plain(one[name]) for name in ("type", "reference", "locator") if one.get(name)]
        day = _day_in(one.get("at"))
        if len(told) > 1 and told[1].startswith("Email from ") and not misworded_email(told[1]):
            told = told[1:]  # cited as everywhere: it says what it is, and when it came
        elif day:
            told.append(f"of {_said(day)}")
        if text := ", ".join(dict.fromkeys(part for part in told if part)):
            found.append((day.isoformat() if day else "", text))
        else:
            bare = True
    return sorted(dict.fromkeys(found), key=lambda source: source[0]), bare


def _said(day: date) -> str:
    return f"{day:%B} {day.day}, {day.year}"


def _day_in(value: object) -> date | None:
    """The New York day of a date, or of a moment with its zone; `None` when it is neither."""
    if not isinstance(value, str):
        return None
    try:
        if not _MOMENT.match(value):
            return date.fromisoformat(value)
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return None if moment.tzinfo is None else moment.astimezone(_ZONE).date()


def _word(value: object, where: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        _refuse("form_not_known", where)
    return value.strip().casefold().replace(" ", "_").replace("-", "_") or None


@dataclass
class _Item:
    """One action on its way over, and what it lacked."""

    old: Mapping[str, Any]
    name: str
    made_on: date
    seen: str | None
    lacks: list[str] = field(default_factory=list)
    facts: list[str] = field(default_factory=list)
    #: What it says of its date when that is no day; the page has no other place for it.
    timing: str = ""

    def cut(self, text: str, most: int, what: str) -> str:
        """`text`, shortened when it is too long; that is then said among what is lacking."""
        if len(text) > most:
            self.lacks.append(f"{what}_shortened")
        return _cut(text, most)

    def of(self, name: str) -> list[str]:
        return _words(self.old.get(name), f"{self.name}.{name}")

    def fact(self, label: str, name: str) -> None:
        self.facts += [f"{label}: {self.cut(text, _LONG, name)}" for text in self.of(name)]

    def dated(self, label: str, name: str) -> None:
        day = _day_in(self.old.get(name))
        if day is None:
            self.fact(label, name)
        else:
            self.facts.append(f"{label}: {_said(day)}")

    def sources(self, name: str) -> list[str]:
        found, bare = _sources(self.old.get(name), f"{self.name}.{name}")
        self.lacks += [f"{name}_without_words"] if bare else []
        return [self.cut(text, _LONG, name) for _, text in found]

    def replaced_by(self) -> str:
        """What it says of its successor, on one line."""
        value = self.old.get("supersession")
        if isinstance(value, Mapping):
            told, bare = _sources(value.get("evidence"), f"{self.name}.supersession")
            self.lacks += ["supersession_source_without_words"] if bare else []
            value = {name: _flat(one) for name, one in value.items() if name != "evidence"}
            if told:
                # Beside a field "sources" of its own, whose words stay.
                label = "sources" if "sources" not in value else "sources of its evidence"
                value[label] = "; ".join(text for _, text in told)
        said = "; ".join(_words(value, f"{self.name}.supersession"))
        return self.cut(said, _LONG, "supersession")

    def title(self) -> str:
        said = " ".join(self.of("required_action"))
        if not said:
            _refuse("action_without_words", self.name)
        if len(said) <= _TITLE:
            return said.rstrip(".")
        self.lacks.append("title_shortened")
        # In full below, so that nothing of it is lost.
        parts = [said[at : at + _LONG] for at in range(0, len(said), _LONG)]
        self.facts += [f"In full: {parts[0]}", *(f"Continued: {part}" for part in parts[1:])]
        first = re.split(r"(?<=[.;])\s", said, maxsplit=1)[0].rstrip(".;")
        return _cut(first, _TITLE).replace(" ...", "\u2026")

    def owner(self) -> tuple[str | None, str]:
        said = "; ".join(self.of("owner_as_reported_or_proposed"))
        if not said:
            self.lacks.append("owner_not_stated")
            return None, "unknown"
        proven = _word(self.old.get("ownership_verification"), f"{self.name}.ownership")
        if proven != "verified":
            self.lacks.append("owner_not_verified")
        if len(said) > _OWNER:
            self.facts.append(f"Owner in the earlier list: {self.cut(said, _LONG, 'owner')}")
        return self.cut(said, _OWNER, "owner"), "verified" if proven == "verified" else "unverified"

    def due(self) -> Due | None:
        said = "; ".join(self.of("timing_as_reported_or_recommended"))
        value = self.old.get("due_date")
        if value in (None, ""):
            if said:
                self.timing = said
                self.facts.append(f"Timing in the earlier list: {self.cut(said, _LONG, 'timing')}")
            return None
        day = _day_in(value)
        if day is None:
            self.lacks.append("date_not_readable")
            told = [text for text in (_plain(value), said) if text]
            self.timing = "; ".join(told)
            self.facts += [
                f"Date in the earlier list: {self.cut(text, _LONG, 'timing')}" for text in told
            ]
            return None
        # Whether somebody promised it is not in the list: so nothing is overdue by it yet.
        self.lacks.append("date_basis_not_stated")
        basis = "The earlier action list does not say who set this date."
        return Due(day.isoformat(), "target", f"{basis} {self.cut(said, _LONG, 'timing')}".strip())

    def history(self) -> tuple[Step, ...]:
        found = self.old.get("history")
        steps = []
        for one in found if isinstance(found, list) else [] if found is None else [found]:
            day, rest = None, one
            if isinstance(one, Mapping):
                key = next((k for k in _DATES if _day_in(one.get(k)) is not None), None)
                if key is not None:
                    day, rest = _day_in(one[key]), {k: v for k, v in one.items() if k != key}
                where = f"{self.name}.history"
                told, bare = _sources(rest.pop("evidence", None), where)
                self.lacks += ["history_source_without_words"] if bare else []
                shown = "; ".join(text for _, text in told)
                rest = {k: _flat(v) for k, v in rest.items()} | (
                    {"sources": shown} if shown else {}
                )
                # The event itself comes first, without its label.
                event = _plain(rest.pop("event", ""))
                rest = {"": event} | rest if event else rest
            whole = "; ".join(_words(rest, f"{self.name}.history"))
            said = _cut(whole, _LONG)
            if said != whole:
                self.lacks.append("history_step_shortened")
            if not said:
                self.lacks.append("history_step_without_words")
            elif day is None:
                self.lacks.append("history_step_without_a_date")
                self.facts.append(f"Earlier, without a date: {said}")
            else:
                steps.append(Step(day.isoformat(), said))
        steps.sort(key=lambda step: step.day)
        carried = "Carried over from the earlier action list."
        if left := len(steps):
            # The outcome of the last one is a fact of its own; My PA's versions keep them all.
            self.lacks.append("history_left_in_the_list")
            first, last = (_said(date.fromisoformat(s.day)) for s in (steps[0], steps[-1]))
            when = first if first == last else f"{first} to {last}"
            carried += f" Its history there: {left} step{'s' if left > 1 else ''}, {when}."
        return (Step(self.made_on.isoformat(), carried),)

    def closure(self, status: str, *, replaced: bool) -> Closure | None:
        told = self.sources("closure_evidence")
        said = self.cut("; ".join(told), _LONG, "closure_evidence")
        if status == "superseded":
            if not replaced:
                return None
            by = self.replaced_by() or said or "The earlier action list calls it superseded."
            return Closure("superseded", by)
        # One source that proves something is enough; words that say there is none prove nothing.
        if status != "closed" or all(_NO_PROOF.search(one) for one in told):
            return None
        self.lacks.append("kind_of_proof_not_stated")
        return Closure(EARLIER_LIST, said)


def _flat(value: object) -> object:
    """One level of a history step's own details as one text: `old: x, new: y`."""
    if isinstance(value, Mapping) and not any(
        isinstance(v, Mapping | list) for v in value.values()
    ):
        return ", ".join(f"{name}: {one}" for name, one in value.items() if one is not None)
    if isinstance(value, list) and not any(isinstance(v, Mapping | list) for v in value):
        return ", ".join(str(one) for one in value if one is not None)
    return value


def _strings(value: object) -> list[str]:
    if isinstance(value, Mapping):
        return [text for one in value.values() for text in _strings(one)]
    if isinstance(value, list):
        return [text for one in value for text in _strings(one)]
    return [value] if isinstance(value, str) else []


def _replacements(actions: list[Any]) -> dict[str, list[str]]:
    """The actions of the list that each one names outright as its own replacement: under a
    field for just that, or right after "replaced by". Any other mention closes nothing."""
    names = {str(old["action_id"]) for old in actions}
    found: dict[str, list[str]] = {}
    for old in actions:
        name, value = str(old["action_id"]), old.get("supersession")
        told: set[str] = set()
        for key, one in value.items() if isinstance(value, Mapping) else ():
            if _word(str(key), name) in _BY:
                for text in _strings(one):
                    ids = [part.strip() for part in re.split(r"[,;&]|\band\b", text)]
                    told |= set(ids) if set(ids) <= names else set()
        for text in (*_strings(value), *_strings(old.get("closure_evidence"))):
            for by in _REPLACED_BY.finditer(text):
                rest = text[by.end() :]
                if not _DOUBT.search(re.split(r"[.;:]\s", text[: by.start()])[-1]):
                    told |= {
                        one for one in names if re.match(rf"{re.escape(one)}(?![\w-]|\.\w)", rest)
                    }
        found[name] = sorted(told - {name})
    return found


def _goes_on(name: str, found: Mapping[str, list[str]], over: frozenset[str]) -> bool:
    """Whether its replacement, or that one's own, is an action that is not superseded itself."""
    seen, waiting = {name}, list(found[name])
    while waiting:
        if (one := waiting.pop()) not in over:
            return True
        waiting += [] if one in seen else found[one]
        seen.add(one)
    return False


def _names(said: str, owner: str) -> bool:
    """Whether `said` names the owner, in full or by the first name as the list does."""
    names = {owner.strip(), owner.split()[0]}
    return any(re.search(rf"(?<![\w-]){re.escape(one)}(?![\w-])", said, re.I) for one in names)


def _kind(accountable: str | None, state: str, owner: str) -> str:
    """Whose it is, as the list says it: that nobody verified this is said beside it."""
    if accountable is None:
        return "verification"
    if _names(accountable, owner):
        return "personal_action"
    return "external_wait" if state == "waiting" else "team_action"


def _still_open(item: _Item, accountable: str | None, listed: str) -> Reason | None:
    """Open then and not known to be settled since: to be looked at now, not to be hidden."""
    if _word(item.old.get("priority"), item.name) in _MINOR:
        return None
    who = f"under {accountable}" if accountable else "without an owner"
    why = f"Open on {item.made_on:%b} {item.made_on.day} {who}; not checked since."
    if item.timing:
        why += f" Timing then: {_cut(item.timing.rstrip('.'), _TITLE)}."
    return Reason(why, listed, verify=True)


def _obligation(item: _Item, project: str, owner: str, *, replaced: bool) -> tuple[Obligation, str]:
    status = _word(item.old["status"], item.name) or ""
    if status not in _STATES:
        _refuse("status_not_known", item.name)
    candidate = _word(item.old.get("candidate_kind"), item.name)
    if candidate not in _CATEGORIES:
        _refuse("candidate_kind_not_known", item.name)
    title, (accountable, basis), due = item.title(), item.owner(), item.due()
    history = item.history()
    closure, state = item.closure(status, replaced=replaced), _STATES[status]
    if state == "closed" and closure is None:
        # Closed without a proof is not closed here: somebody has to look.
        state = "unclear"
        if status == "superseded":
            item.lacks.append("superseded_without_a_replacement")
            said = "calls it superseded and names no open or closed action of the list for it"
            told = item.sources("closure_evidence")
        else:
            item.lacks.append("closed_without_proof")
            told = item.sources("closure_evidence")
            said = "calls it closed and gives no proof"
            if told:
                said = "calls it closed, and what it gives as proof seems to say that there is none"
        item.facts += [f"Proof in the earlier list: {text}" for text in told]
        item.facts.append(f"The earlier action list {said}.")
    kind = _kind(accountable, state, owner)
    if item.of("verification_gap"):
        # The same words on nearly every action; "not checked since" says it of each.
        item.lacks.append("verification_gap_left_in_the_list")
    item.dated("Last progress", "last_meaningful_progress")
    item.fact("Outcome of the last check", "current_disposition")
    item.fact("Priority in the earlier list", "priority")
    item.fact("What its closing covers", "closure_scope")
    related = ", ".join(item.of("related_action_ids"))
    item.facts += [f"Related in the earlier list: {related}"] if related else []
    if (closure is None or status != "superseded") and (one := item.replaced_by()):
        item.facts.append(f"Replacement in the earlier list: {one}")
    evidence = item.sources("latest_evidence")
    if left := len(evidence[:-_SOURCES]):
        item.lacks.append("earlier_sources_left_in_the_list")
        evidence = evidence[-_SOURCES:]
        item.facts.append(f"{left} older source{'s' if left > 1 else ''} in the earlier list.")
    if not evidence:
        item.lacks.append("evidence_not_stated")
        evidence = ["no evidence is stated"]
    if item.timing:
        # The latest evidence is what the register's own row prints.
        evidence[-1] += f". Its date in that list: {_cut(item.timing, _TITLE)}"
    listed = f"Earlier action list, {_said(item.made_on)}"
    made = Obligation(
        id=item.name,
        project=project,
        situation="From the earlier action list",
        title=title,
        kind=kind,
        category=_CATEGORIES[candidate],
        done_when="Not stated in the earlier action list.",
        evidence=tuple(
            Evidence(f"{listed}: {text}", "KNOWLEDGE_CAPTURE", EARLIER_LIST, item.seen)
            for text in evidence
        ),
        state=state,
        accountable=accountable,
        owner_basis=basis,
        due=due,
        act_today=None if state == "closed" else _still_open(item, accountable, listed),
        facts=tuple(item.facts),
        closure=closure,
        history=history,
    )
    return made, status


def _checked(actions: list[Any]) -> None:
    """Every action has its own id and no field that is not known here."""
    seen: set[str] = set()
    for old in actions:
        name = old.get("action_id") if isinstance(old, Mapping) else None
        if not isinstance(name, str) or not name.strip():
            _refuse("action_without_an_id")
        if name in seen:
            _refuse("action_named_twice", name)
        seen.add(name)
        if set(old) - _ACTION or _NEEDED - set(old):
            _refuse("action_fields", name)


def carry_over(
    earlier: object,
    *,
    day: date,
    owner: str,
    projects: Mapping[str, str],
    recorded_at: datetime | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The register to start `day` from, and what each action of the earlier list lacked.

    `projects` names every project id of the list, `owner` is the owner's name as the list
    writes it. `recorded_at` is when My PA stored this version of the list: what the list says
    was known then, whenever its own sources came.
    """
    if not isinstance(earlier, Mapping) or set(earlier) != _TOP:
        _refuse("another_action_list")
    if earlier["schema_version"] != "1.0" or not isinstance(earlier["actions"], list):
        _refuse("another_action_list")
    made_on = _day_in(earlier["as_of"])
    if made_on is None:
        _refuse("list_without_its_day")
    if made_on >= day:
        _refuse("list_not_of_an_earlier_day")
    if not owner.strip():
        _refuse("owner_not_named")
    seen = earlier["as_of"] if _MOMENT.match(earlier["as_of"]) else None
    if recorded_at is not None:
        if recorded_at.tzinfo is None or not (
            made_on <= recorded_at.astimezone(_ZONE).date() < day
        ):
            _refuse("recorded_at_another_time")
        seen = recorded_at.isoformat()
    items: list[Obligation] = []
    _checked(earlier["actions"])
    found = _replacements(earlier["actions"])
    over = frozenset(
        str(old["action_id"])
        for old in earlier["actions"]
        if _word(old["status"], str(old["action_id"])) == "superseded"
    )
    said: dict[str, Any] = {}
    counts: Counter[str] = Counter()
    for old in earlier["actions"]:
        name = old["action_id"]
        project = projects.get(str(old["project_id"]))
        if not project or not _plain(project):
            _refuse("project_without_a_name", name)
        item = _Item(old, name, made_on, seen)
        made, status = _obligation(
            item, _plain(project), owner, replaced=_goes_on(name, found, over)
        )
        items.append(made)
        counts[made.state] += 1
        raw = json.dumps(old, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        said[name] = {
            "was": status,
            "is": made.state,
            "not_stated": sorted(set(item.lacks)),
            # What the register has no field for; My PA keeps it in the list's own versions.
            "not_carried": sorted(one for one in _LEFT if old.get(one) not in (None, "", [], {})),
            # The very action, to compare with what My PA keeps.
            "earlier_sha256": hashlib.sha256(raw.encode()).hexdigest(),
        }
    register = register_document(Register(made_on.isoformat(), tuple(items)))
    read_register(json.loads(json.dumps(register)))  # what `plan` will ask of it
    return register, {
        "schema": CARRY_OVER_SCHEMA,
        "list_of": made_on.isoformat(),
        "for_day": day.isoformat(),
        "actions": said,
        "count": len(items),
        "states": dict(sorted(counts.items())),
        # New ids go on from here: none of the earlier ones is given again.
        "next_action_number": earlier["next_action_number"],
        "run_was_pending": bool(earlier["pending_run"]),
    }

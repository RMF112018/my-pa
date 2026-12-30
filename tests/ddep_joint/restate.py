"""MPI-DDEP 07: a worker's second statement of what it read before, beside its first.

A restatement adds no research. So this compares: the times and the sources stay, each gap of
the first return gets one answer, and whatever else differs is named with a reason. It decides
nothing about admission. What passes here goes through `check_research` like any return, against
the reader's own evidence: a gap called an open question does not help where that evidence shows
a source that was not read.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from my_pa.application.joint_research import moment
from tests.ddep_joint.returns import SECOND, ReturnError

_BLOCK = {"of_attempt", "of_return_sha256", "of_prep_sha256", "started", "finished", "gaps",
          "supporting", "changes"}  # fmt: skip
_GAP = {"lane", "scope_id", "original", "disposition", "basis", "claim_ids", "follow_up"}
_SUPPORT = {"new_topic", "source", "place", "lane", "claim_id"}
_CHANGE = {"part", "id", "what", "reason"}
_DISPOSITIONS = ("coverage_gap", "open_question", "caveat", "excluded_source")


@dataclass(frozen=True)
class Restated:
    faults: tuple[str, ...]
    #: For a person: numbers of an assertion that are not the ones of the first return.
    review: tuple[tuple[str, str], ...]
    seconds: float


def _parts(given: Mapping[str, Any]) -> dict[tuple[str, str], Any]:
    """Every part that can differ, by the name that `changes` uses for it."""
    parts: dict[tuple[str, str], Any] = {}
    for row in given["lanes"]:
        parts["lanes", f"{row['lane']}/{row['scope_id']}"] = {
            k: v
            for k, v in row.items()
            if k != "gaps"  # each gap has its own answer
        }
    for name, key in (("claims", "claim_id"), ("new_topics", "id"), ("topics", "topic_id")):
        parts |= {(name, str(row[key])): row for row in given[name]}
    result = given["result"]
    parts["result", "result"] = result and {
        **result, "set_aside_notes": result.get("set_aside_notes", [])
    }  # fmt: skip
    return parts


def _numbers(text: str) -> Counter[str]:
    words = (word.strip(".,;:()[]$%").replace(",", "") for word in text.split())
    return Counter(word for word in words if any(c.isdigit() for c in word))


def restated(
    first: bytes,
    second: bytes,
    first_prep: bytes | None,
    second_prep: bytes | None,
    families: Mapping[str, str],
    excluded: Iterable[str] = (),
) -> Restated:
    """`families` names each source's own lane; `excluded` are the sources that do not count."""
    try:
        return _restated(json.loads(first), json.loads(second), first, first_prep, second_prep,
                         families, set(excluded))  # fmt: skip
    except (KeyError, TypeError, AttributeError, ValueError) as error:
        raise ReturnError(f"a restatement not as described: {error!r}") from error


def _restated(
    old: Mapping[str, Any], new: Mapping[str, Any], first: bytes, first_prep: bytes | None,
    second_prep: bytes | None, families: Mapping[str, str], excluded: set[str],
) -> Restated:  # fmt: skip
    block = new["restatement"]
    if new["schema"] != SECOND or set(block) != _BLOCK:
        raise ReturnError("no restatement")
    for part, keys in (("gaps", _GAP), ("supporting", _SUPPORT), ("changes", _CHANGE)):
        if any(set(row) != keys for row in block[part]):
            raise ReturnError(f"restatement.{part}: other keys")
    faults = []
    prep = None if first_prep is None else hashlib.sha256(first_prep).hexdigest()
    said = (block["of_attempt"], block["of_return_sha256"], block["of_prep_sha256"])
    if said != (old["attempt_id"], hashlib.sha256(first).hexdigest(), prep):
        faults.append("restates_another_return")
    if new["attempt_id"] == old["attempt_id"]:
        faults.append("attempt_used_before")
    if new["times"] != old["times"]:
        faults.append("first_times_changed")
    began, ended = moment(block["started"]), moment(block["finished"])
    if not moment(old["times"]["finished"]) <= began <= ended:
        faults.append("impossible_times_of_the_restatement")
    faults += _reads(old, new, excluded)
    faults += _gaps(old, new, block["gaps"], excluded)
    faults += _support(old, new, block["supporting"], families)
    named = {(row["part"], row["id"]) for row in block["changes"]
             if str(row["what"]).strip() and str(row["reason"]).strip()}  # fmt: skip
    if len(named) != len(block["changes"]):
        faults.append("a_change_twice_or_without_its_reason")
    before, after = _parts(old), _parts(new)
    differ = {key for key in before.keys() | after.keys() if before.get(key) != after.get(key)}
    if first_prep != second_prep:
        differ.add(("prep", "PREP.md"))
    faults += [f"change_not_said:{part}:{name}" for part, name in sorted(differ - named)]
    faults += [f"change_not_found:{part}:{name}" for part, name in sorted(named - differ)]
    review = []
    for (part, name), was in before.items():
        now = after.get((part, name))
        if part != "claims":
            continue
        basis = was["numeric_basis"]
        if basis is not None and not isinstance(basis, str):
            try:
                kept = now is not None and json.loads(now["numeric_basis"]) == basis
            except (TypeError, ValueError):
                kept = False
            if not kept:
                faults.append(f"numeric_basis_not_kept:{name}")
        if now is None:
            continue
        odd = _numbers(was["assertion"]), _numbers(now["assertion"])
        review += [(name, number) for number in sorted((odd[0] - odd[1]) + (odd[1] - odd[0]))]
    return Restated(tuple(dict.fromkeys(faults)), tuple(review), (ended - began).total_seconds())


def _reads(old: Mapping[str, Any], new: Mapping[str, Any], excluded: set[str]) -> list[str]:
    """The same sources with the same digests. Only an excluded one no longer counts."""

    def rows(given: Mapping[str, Any]) -> dict[tuple[str, str], tuple[int, dict[str, str]]]:
        return {(r["lane"], r["scope_id"]): (r["found"], {s["source"]: s["sha256"]
                for s in r["read"]}) for r in given["lanes"]}  # fmt: skip

    was, now, faults = rows(old), rows(new), []
    for key in sorted(was.keys() | now.keys()):
        name = ":".join(key)
        if key not in was or key not in now:
            faults.append(f"lane_added_or_dropped:{name}")
            continue
        if was[key][1] != now[key][1]:
            faults.append(f"other_sources_than_before:{name}")
        fewer = was[key][0] - now[key][0]
        if fewer and not 0 < fewer <= len(excluded):
            faults.append(f"other_count_than_before:{name}")
        if set(now[key][1]) & excluded:
            faults.append(f"excluded_source_read:{name}")
    stale = {(r["lane"], r["scope_id"]) for r in old["lanes"] if r["current"] == "stale"}
    for row in new["lanes"]:
        key = (row["lane"], row["scope_id"])
        # The newest version was read, but its data are old: a claim has to go on saying so.
        if key in stale and row["current"] == "verified" and not any(
            "stale" in " ".join([c["assertion"], *c["limitations"]]).lower()
            for c in new["claims"] if c["lane"] == row["lane"]
        ):  # fmt: skip
            faults.append(f"old_data_not_said:{':'.join(key)}")
    return faults


def _gaps(
    old: Mapping[str, Any], new: Mapping[str, Any], answers: list[Mapping[str, Any]],
    excluded: set[str],
) -> list[str]:  # fmt: skip
    faults = []
    asked = Counter((r["lane"], r["scope_id"], g["description"])
                    for r in old["lanes"] for g in r["gaps"])  # fmt: skip
    given = Counter((a["lane"], a["scope_id"], a["original"]) for a in answers)
    if asked != given:
        faults.append(f"gaps_not_each_answered_once:{(asked - given).total()}"
                      f":{(given - asked).total()}")  # fmt: skip
    minor = {(r["lane"], r["scope_id"], g["description"])
             for r in old["lanes"] for g in r["gaps"] if not g["material"]}  # fmt: skip
    kept = {(r["lane"], r["scope_id"], g["description"]): g["material"]
            for r in new["lanes"] for g in r["gaps"]}  # fmt: skip
    claims = {claim["claim_id"]: claim for claim in new["claims"]}
    topics = {topic["topic_id"]: topic for topic in new["topics"]}
    for n, one in enumerate(answers):
        name, what = f"{one['lane']}:{n}", one["disposition"]
        where = (one["lane"], one["scope_id"], one["original"])
        if what not in _DISPOSITIONS or not str(one["basis"]).strip():
            faults.append(f"gap_without_a_disposition:{name}")
        if kept.get(where) is not {"coverage_gap": True, "caveat": False}.get(what):
            faults.append(f"gap_is_not_where_its_disposition_says:{name}")
        if what == "caveat" and where not in minor:
            faults.append(f"material_gap_called_a_caveat:{name}")
        if what == "excluded_source" and not excluded:
            faults.append(f"nothing_is_excluded:{name}")
        if what != "open_question":
            continue
        mine = [claims.get(claim_id) for claim_id in one["claim_ids"]]
        if not mine or not str(one["follow_up"] or "").strip():
            faults.append(f"open_question_without_a_claim:{name}")
        for claim in mine:
            if claim is None or not claim["next_question"] or not claim["limitations"]:
                faults.append(f"open_question_not_said_as_open:{name}")
            elif topics and not topics.get(claim["topic_id"], {}).get("questions"):
                faults.append(f"open_question_not_in_its_topic:{name}")
    return faults


def _support(
    old: Mapping[str, Any], new: Mapping[str, Any], moved: list[Mapping[str, Any]],
    families: Mapping[str, str],
) -> list[str]:  # fmt: skip
    """A new topic names sources of its own lane. Its other support stays, as a claim there."""
    faults = []
    claims = {claim["claim_id"]: claim for claim in new["claims"]}
    said = {(r["new_topic"], r["source"], r["place"]): r for r in moved}
    for topic in new["new_topics"]:
        if any(families.get(s["source"]) != topic["lane"] for s in topic["sources"]):
            faults.append(f"new_topic_with_a_source_of_another_lane:{topic['id']}")
    for topic in old["new_topics"]:
        for one in topic["sources"]:
            lane = families.get(one["source"])
            if lane == topic["lane"]:
                continue
            row = said.get((topic["id"], one["source"], one["place"]))
            claim = claims.get(row["claim_id"]) if row else None
            if claim is None or row is None or not (
                row["lane"] == claim["lane"] == lane and claim["topic_id"] == topic["id"]
                and any((s["source"], s["place"]) == (one["source"], one["place"])
                        for s in claim["sources"])
            ):  # fmt: skip
                faults.append(f"support_dropped:{topic['id']}:{one['source']}")
    return faults

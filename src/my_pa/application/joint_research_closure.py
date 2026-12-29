"""MPI-DDEP 07: when another lane's evidence closes a lane's open question, and when it does not.

One topic holds many questions, so a claim on the same topic is not yet an answer. Whoever joins
the day writes one row for each question that is closed:

    {"question": "...", "topic_id": "...", "record": "...", "asks": "receipt",
     "claim_id": "...", "source": "id@version", "place": "/...", "quote": "...",
     "reason": "...", "does_not_show": ["..."], "written_by": "..."}

The row is a typed edge: from one question of one lane, about one record, to one place in one
version of one source, read by the independent reader in the scope and before the cutoff.

`account` goes the other way and leaves no question out: each one that a lane could not resolve
is closed by its own edge, or stays open under its own name in its own topic. A topic that has
some question does not speak for the others.

An answer from another scope needs more than a topic that both scopes share: the source that the
question itself cites, in the scope of the question, has to name the message that answers. That
place is the link (`link`), with its own version and digest. Without it the question stays open.

The row is not believed. What it says is looked up in the question, the claim and the source as
the independent reader found it. Only one kind of question can be closed: whether a named record
was sent and received. A receipt shows no approval, signature or release, so a question that asks
for one stays open.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from my_pa.application.joint_research import Evidence, Plan, digest, moment

__all__ = ["ROW", "Closures", "account", "linked"]

ROW: Final = {
    "question", "topic_id", "record", "asks", "claim_id", "source", "place", "quote", "reason",
    "does_not_show", "written_by",
}  # fmt: skip
_SENT = re.compile(r"\b(sen[dt]|transmi\w+|receipt|received|recipient)\b", re.IGNORECASE)
_MORE = re.compile(
    r"\b(approv\w*|releas\w*|sign\w*|certif\w*|accept\w*|clear\w*|authori[sz]\w*|permanent\w*)\b",
    re.IGNORECASE,
)
_HEDGE = re.compile(
    r"\?|n't\b|\b(not|never|no|if|once|when|will|would|should|may|might|could|think|believe|assume"
    r"|probably|perhaps|maybe|expect\w*|pending|yet|but|except|only|part\w*|draft|unsure|seems?"
    r"|appears?|wrong|incomplete|missing)\b",
    re.IGNORECASE,
)


def _plain(text: object) -> str:
    return " ".join(re.findall(r"\w+", str(text).lower()))


def _holds(text: object, phrase: str) -> bool:
    return bool(_plain(phrase)) and f" {_plain(phrase)} " in f" {_plain(text)} "


def _texts(value: object) -> list[str]:
    if isinstance(value, Mapping):
        return [text for one in value.values() for text in _texts(one)]
    if isinstance(value, Sequence) and not isinstance(value, str):
        return [text for one in value for text in _texts(one)]
    return [str(value)]


def linked(topic: Mapping[str, Any], claim_id: str) -> bool:
    """The topic says "Answered" and names the claim in the same sentence."""
    return any(
        re.match(r"answered\b", part, re.IGNORECASE)
        and claim_id in re.findall(r"[A-Za-z][\w-]*\w", part)
        for text in topic.values() if isinstance(text, str)
        for part in re.split(r"(?<=[.;])\s+", text)
    )  # fmt: skip


@dataclass(frozen=True)
class Closures:
    rows: Sequence[Mapping[str, Any]]
    plan: Plan
    evidence: Evidence
    #: For each `id@version`: where its payload stands, and the payload.
    payloads: Mapping[str, tuple[str, Any]]

    def row(self, question: str) -> Mapping[str, Any] | None:
        found = [row for row in self.rows if row.get("question") == question]
        return found[0] if len(found) == 1 else None

    def _at(self, source: str, place: str) -> tuple[Any, Any]:
        """What stands at a place, and the object around it."""
        start, value = self.payloads[source]
        around: Any = None
        if not place.startswith(start + "/"):
            raise KeyError(place)
        for step in place[len(start) + 1 :].split("/"):
            around = value
            value = value[int(step)] if isinstance(value, list) else value[step]
        return value, around

    def _link(
        self, asked: Mapping[str, Any], lane: str, scope: str, message: object
    ) -> dict[str, Any] | None:
        """The place that the question cites in its own scope and that names this message."""
        for one in asked.get("sources", ()) if message else ():
            for own in self.evidence.receipts:
                if (own.key, own.lane, own.scope_id) != (one["source"], lane, scope):
                    continue
                if own.available_at >= self.plan.cutoff or one["place"] not in dict(own.places):
                    continue
                try:
                    there = self._at(one["source"], one["place"])[0]
                except (KeyError, IndexError, ValueError, TypeError):
                    continue
                if any(_holds(text, str(message)) for text in _texts(there)):
                    return {
                        "source": own.key, "place": one["place"], "scope": scope,
                        "payload_sha256": own.content_sha256, "names": message,
                    }  # fmt: skip
        return None

    def check(
        self, asked: Mapping[str, Any], lane: str, scope: str, topic: Mapping[str, Any],
        claims: Sequence[Mapping[str, Any]],
    ) -> tuple[list[str], dict[str, Any]]:  # fmt: skip
        """Why this question stays open; with no reason, the trace of how it was closed."""
        row = self.row(asked["claim_id"])
        if row is None:
            return ["no single resolution"], {}
        if set(row) != ROW or not all(row.values()) or not all(row["does_not_show"]):
            return ["the resolution is not whole"], {}
        no: list[str] = []
        cells = {(cell.topic_id, cell.lane, cell.scope_id) for cell in self.plan.cells()}
        name = asked["topic_id"]
        if not name == row["topic_id"] == topic.get("topic_id"):
            no.append("another topic")
        if (name, lane, scope) not in cells:
            no.append("the question is outside its scope")
        said, wants = f"{asked['assertion']} {asked['next_question']}", str(asked["next_question"])
        if not _holds(said, row["record"]):
            no.append("the question names another record")
        if row["asks"] != "receipt" or not _SENT.search(wants) or _MORE.search(wants):
            no.append("the question asks for more than a receipt")
        found = [claim for claim in claims if claim["claim_id"] == row["claim_id"]]
        claim = found[0] if len(found) == 1 else None
        if claim is None or not linked(topic, row["claim_id"]):
            return [*no, "the topic does not link the answer"], {}
        if claim["topic_id"] != name:
            no.append("the claim is of another topic")
        if claim["lane"] == lane:
            no.append("the claim is of the same lane")
        if claim["classification"] != "confirmed_primary":
            no.append("the claim is not confirmed")
        if not any(
            one["source"] == row["source"]
            and (row["place"] == one["place"] or row["place"].startswith(one["place"] + "/"))
            for one in claim["sources"]
        ):
            no.append("the claim does not cite this place and version")
        receipts = [r for r in self.evidence.receipts if r.key == row["source"]]
        if len(receipts) != 1:
            return [*no, "the source is not verified"], {}
        receipt = receipts[0]
        if receipt.lane != claim["lane"] or (name, receipt.lane, receipt.scope_id) not in cells:
            no.append("the source is outside the scope of the topic")
        if receipt.origin_relation != "original":
            no.append("the source is no original")
        if receipt.available_at >= self.plan.cutoff:
            no.append("the source is not before the cutoff")
        newest = max(
            (r for r in self.evidence.receipts
             if r.source_id == receipt.source_id and r.available_at < self.plan.cutoff),
            key=lambda r: r.available_at, default=receipt,
        )  # fmt: skip
        if newest.version != receipt.version:
            no.append("there is a newer version")
        try:
            words, around = self._at(row["source"], row["place"])
        except (KeyError, IndexError, ValueError, TypeError):
            return [*no, "the place is not there"], {}
        if row["place"] not in dict(receipt.places):
            no.append("the place is not verified")
        if words != row["quote"]:
            no.append("the quote is not the whole text of the place")
        if not re.search(r"\breceived\b", str(words), re.IGNORECASE) or _HEDGE.search(str(words)):
            no.append("the answer is no clear receipt")
        payload = self.payloads[row["source"]][1]
        if not any(_holds(text, row["record"]) for text in _texts(payload)):
            no.append("the source is about another record")
        about = around if isinstance(around, Mapping) else {}
        if "sent_at" in about and moment(about["sent_at"]) >= self.plan.cutoff:
            no.append("the answer is not before the cutoff")
        letters = payload.get("messages", ()) if isinstance(payload, Mapping) else ()
        named = {m["message_id"] for m in letters if _holds(said, m["message_id"])}
        if named and about.get("message_id") not in named:
            no.append("the question names another message")
        link = None
        if receipt.scope_id != scope:
            link = self._link(asked, lane, scope, about.get("message_id"))
            if link is None:
                no.append("nothing links the question to the other scope")
        trace = {
            **row, "question_lane": lane, "question_scope": scope,
            "question_said": asked["assertion"], "question_next": asked["next_question"],
            "answer_lane": claim["lane"], "answer_scope": receipt.scope_id,
            "answer_said": claim["assertion"], "payload_sha256": receipt.content_sha256,
            "available_at": receipt.available_at.isoformat(),
            "message": {k: about[k] for k in ("message_id", "from", "to", "sent_at")
                        if k in about},
            "link": link, "link_sha256": None if link is None else digest(link),
        }  # fmt: skip
        return no, {} if no else trace


def _claims_of(report: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The claims of a report with the source and place of each reference beside them."""
    at = {
        one["source_ref_id"]: {
            "source": f"{one['record_id']}@{one['version']}",
            "place": one["locator"],
            "scope_id": one["scope_id"],
        }
        for one in report["sources"]
    }
    return [
        {**claim, "lane": report["lane"], "sources": [at[ref] for ref in claim["source_ref_ids"]]}
        for claim in report["claims"]
    ]


def account(
    reports: Sequence[Mapping[str, Any]],
    synthesis: Mapping[str, Any],
    closures: Closures,
    more: Sequence[Mapping[str, Any]] = (),
) -> tuple[list[dict[str, Any]], list[str]]:
    """What became of every question that a lane asked, and what is wrong with it.

    A question is a claim that is unresolved, or that names what to ask next. When the synthesis
    repeats one word for word on the same sources, that is the same question under a second
    name (`also`), and it ends as the first one does.

    `more`: claims that the synthesis made itself, in the form of a worker's return.
    """
    final = [report for report in reports if report["phase"] == "final"]
    claims = [*(claim for report in final for claim in _claims_of(report)), *map(dict, more)]
    topics = {topic["topic_id"]: topic for topic in synthesis["topic_results"]}
    cells = closures.plan.cells()
    rows: list[dict[str, Any]] = []
    faults: list[str] = []
    asked: dict[str, dict[str, Any]] = {}
    also: dict[str, list[str]] = {}
    settled = {row.get("question") for row in closures.rows}
    for claim in claims:
        if claim["classification"] == "unresolved" or str(claim["next_question"] or "").strip():
            cited = sorted((one["source"], one["place"]) for one in claim["sources"])
            same = digest(
                [
                    claim["topic_id"],
                    claim["lane"],
                    claim["assertion"],
                    claim["next_question"],
                    cited,
                ]
            )
            if same not in asked or claim["claim_id"] in settled:
                asked[same] = claim
            also.setdefault(same, []).append(claim["claim_id"])
    for same, claim in asked.items():
        name, lane, topic = claim["claim_id"], claim["lane"], topics.get(claim["topic_id"], {})
        scopes = {one["scope_id"] for one in claim["sources"] if "scope_id" in one} or {
            cell.scope_id
            for cell in cells
            if (cell.topic_id, cell.lane) == (claim["topic_id"], lane)
        }
        row = {
            "question": name, "lane": lane, "topic_id": claim["topic_id"],
            "scopes": sorted(scopes), "asks": claim["next_question"],
            "also": [one for one in also[same] if one != name],
        }  # fmt: skip
        if closures.row(name) is not None:
            why = ["the question is in more than one scope"]
            trace: dict[str, Any] = {}
            if len(scopes) == 1:
                why, trace = closures.check(claim, lane, min(scopes), topic, claims)
            if not why:
                rows.append({**row, "status": "closed", "edge": trace})
                continue
            faults += [f"not_closed:{name}:{reason}" for reason in why]
        if not set(also[same]) & set(topic.get("claim_ids", ())) or not topic.get("questions"):
            faults.append(f"open_question_dropped:{name}")
            rows.append({**row, "status": "unaccounted"})
        elif not str(claim["next_question"] or "").strip():
            faults.append(f"open_question_without_its_question:{name}")
            rows.append({**row, "status": "unaccounted"})
        else:
            rows.append({**row, "status": "open"})
    known = {name for names in also.values() for name in names}
    faults += [
        f"closure_of_no_open_question:{row.get('question')}"
        for row in closures.rows
        if row.get("question") not in known
    ]
    return rows, faults

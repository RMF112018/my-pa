"""Semantic constraint signals: the judge's prompt and how its answer is read (WP-LMR-3).

The title rules in `domain.project_controls.signals` cannot recognise mail about a
Constraint that never says its title. This module is the pure half of the reader
that can: for one message and one Project it names the few open Constraints whose
indexed vectors are closest to the message's, builds the judge prompt (version
`PROMPT_VERSION`, the "prompt v2" of the 2026-12-05 comparison run) and reads the
answer back into Constraint identifiers. It stores nothing and calls nothing.

**What the judge is shown.** The Project's name and number, the names of the
Principal's other Projects (so "mail about another project" is a reason the judge
can give), and for each candidate Constraint its code, the first line of its
description and at most `MAX_STATUS_CHARS` of its latest status; then the
message's subject and its cleaned body (URL-defense banners and quoted tails
removed, `clean_mail_text`) cut to `MAX_BODY_CHARS`.

**What is believed.** Only a code that was among the candidates shown. Any other
code is dropped and counted, never mapped to a Constraint by a guess. An answer
that is not `{"relevant": [<string>, ...]}` is not an answer
(`relevant_labels` returns `None`).

**What is never judged.** Calendar protocol mail and the owner's own
self-generated digests (`skip_reason`): the same two rules the shared index uses,
so the reader and the index can never disagree about them.

Changing the prompt text, its version, the candidate count or the cut lengths is a
new `PROMPT_VERSION`; the sweep then judges every message in its window again.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from my_pa.domain.search.semantic_sources import (
    clean_mail_text,
    is_calendar_mail,
    is_derived_mail,
)

__all__ = [
    "JUDGE_TASK",
    "MAX_BAD_OUTPUT_ATTEMPTS",
    "MAX_BODY_CHARS",
    "MAX_OTHER_PROJECTS",
    "MAX_PROMPT_CHARS",
    "MAX_STATUS_CHARS",
    "PROMPT_VERSION",
    "SEMANTIC_RULE_VERSION",
    "SEMANTIC_SCORE",
    "TOP_K",
    "JudgeCandidate",
    "ProjectLabel",
    "ScanOutcome",
    "SkipReason",
    "first_line",
    "judge_system_prompt",
    "judge_user_prompt",
    "relevant_labels",
    "skip_reason",
]

#: The rule version stored on every semantic signal and scan (`[a-z0-9_]`, like the
#: title rules' `constraint_signal_v3`). A change rescans every message in the window.
SEMANTIC_RULE_VERSION: Final = "semantic_v1"
#: The judge prompt's version, stored on every semantic signal and scan.
PROMPT_VERSION: Final = "csig-judge-v2"
#: The closed task name a judge request carries (for counts, never logged text).
JUDGE_TASK: Final = "constraint_signal_judge"
#: How many of the Project's open Constraints, nearest first, the judge is shown.
TOP_K: Final = 5
#: The most of a message body the judge reads, after cleaning.
MAX_BODY_CHARS: Final = 3500
#: The most of a Constraint's latest status the judge reads.
MAX_STATUS_CHARS: Final = 300
#: The bound on the whole user prompt (five candidates and a full body fit well inside).
MAX_PROMPT_CHARS: Final = 8000
#: The most other Projects the prompt names as "other projects".
MAX_OTHER_PROJECTS: Final = 5
#: What a semantic signal scores: above the title rules' match threshold, below
#: every cited-code or reference hit, because the judge gives no strength of its own.
SEMANTIC_SCORE: Final = 60
#: A message whose answer was unreadable is judged again at most this many times
#: under one version; then it waits for new text or a new version.
MAX_BAD_OUTPUT_ATTEMPTS: Final = 3


class ScanOutcome(StrEnum):
    """What a semantic scan of one message concluded (stored on its scan row)."""

    JUDGED = "judged"
    SKIPPED = "skipped"
    BAD_OUTPUT = "bad_output"


class SkipReason(StrEnum):
    """Why a message is deterministically not judged."""

    CALENDAR = "calendar"
    DERIVED = "derived"
    NO_CANDIDATES = "no_candidates"


@dataclass(frozen=True, slots=True)
class ProjectLabel:
    """How the prompt names a Project: its name and, when it has one, its number."""

    name: str
    number: str | None = None

    def render(self) -> str:
        name = " ".join(self.name.split())
        number = (self.number or "").strip()
        return f"{name} (project {number})" if number else name


@dataclass(frozen=True, slots=True)
class JudgeCandidate:
    """One open Constraint shown to the judge, and the label the judge answers with."""

    constraint_id: str
    label: str
    title: str
    status: str | None = None

    def line(self) -> str:
        status = (self.status or "")[:MAX_STATUS_CHARS]
        return f"- {self.label}: {self.title} | latest status: {status}"


def first_line(description: str | None) -> str:
    """A Constraint's title: the first line of its description."""
    lines = (description or "").splitlines()
    return lines[0].strip() if lines else ""


def skip_reason(subject: str | None) -> SkipReason | None:
    """Why a message is never judged, or `None`: calendar protocol mail, or a digest."""
    if is_calendar_mail(subject):
        return SkipReason.CALENDAR
    if is_derived_mail(subject):
        return SkipReason.DERIVED
    return None


def judge_system_prompt(project: ProjectLabel, others: Sequence[ProjectLabel] = ()) -> str:
    """The prompt-v2 instruction for one Project, naming the other Projects it must not take."""
    named = [other.render() for other in others[:MAX_OTHER_PROJECTS]]
    other_projects = (
        f"mail about other projects such as {', '.join(named)}"
        if named
        else "mail about other projects"
    )
    return (
        f"You triage construction-project email for {project.render()} against its log of "
        "open constraints (things blocking or at risk of blocking work). "
        "For each listed constraint, decide whether the email MATERIALLY concerns THAT "
        "SPECIFIC constraint: it reports progress, a decision, a date, a problem, a request, "
        "approval or a deliverable for the exact issue the constraint describes. "
        "Not relevant: a different issue on the same topic or trade (e.g. an RFI that merely "
        "has GMP in its number is not about the GMP agreement; a fence permit is not the "
        "master permit); passing mentions; meeting scheduling, invitations or acceptances; "
        f"{other_projects}; newsletters; status logs or digests restating many items. "
        "Most emails concern none of the listed constraints. When unsure, leave it out. "
        'Answer only JSON: {"relevant": ["<code>", ...]} using the codes given, or '
        '{"relevant": []}.'
    )


def judge_user_prompt(
    candidates: Sequence[JudgeCandidate], *, subject: str | None, body: str | None
) -> str:
    """The constraints shown and the message itself, its body cleaned and cut."""
    listing = "\n".join(candidate.line() for candidate in candidates)
    text = clean_mail_text(body or "")[:MAX_BODY_CHARS]
    return f"Constraints:\n{listing}\n\nEmail subject: {subject or ''}\nEmail text:\n{text}"


def relevant_labels(output: Mapping[str, object]) -> tuple[str, ...] | None:
    """The labels the judge answered, in order and once each; `None` when malformed."""
    raw = output.get("relevant")
    if not isinstance(raw, list) or not all(isinstance(label, str) for label in raw):
        return None
    return tuple(dict.fromkeys(label.strip() for label in raw if label.strip()))

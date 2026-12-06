"""Semantic constraint signals: the judge's prompt and how its answer is read (WP-LMR-3).

The title rules in `domain.project_controls.signals` cannot recognise mail about a
Constraint that never says its title. This module is the pure half of the reader
that can: for one message it names the few open Constraints, across every Project
the message is linked to, whose indexed vectors are closest to the message's,
builds the judge prompt (version `PROMPT_VERSION`: the "prompt v2" of the
2026-12-05 comparison run, v2.1 once each Constraint names its Project) and reads
the answer back into Constraint identifiers. It stores nothing and calls nothing.

**What the judge is shown.** The linked Projects by name and number (all of them,
with the rule that mail about a different Project than the Constraint's is not
relevant, when there is more than one), the names of a few of the Principal's other
Projects, and for each candidate Constraint its label, its Project, the first line
of its description and at most `MAX_STATUS_CHARS` of its latest status; then the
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
    "MAX_LABEL_CHARS",
    "MAX_OTHER_PROJECTS",
    "MAX_PROJECT_CHARS",
    "MAX_PROMPT_CHARS",
    "MAX_STATUS_CHARS",
    "MAX_SUBJECT_CHARS",
    "MAX_TITLE_CHARS",
    "PROMPT_VERSION",
    "SEMANTIC_RULE_VERSION",
    "SEMANTIC_SCORE",
    "TOP_K",
    "JudgeCandidate",
    "ProjectLabel",
    "ScanOutcome",
    "SkipReason",
    "distinct_labels",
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
PROMPT_VERSION: Final = "csig-judge-v2.1"
#: The closed task name a judge request carries (for counts, never logged text).
JUDGE_TASK: Final = "constraint_signal_judge"
#: How many open Constraints, nearest first across the linked Projects, the judge is shown.
TOP_K: Final = 5
#: The most of a message body the judge reads, after cleaning.
MAX_BODY_CHARS: Final = 3500
#: The most of a Constraint's latest status the judge reads.
MAX_STATUS_CHARS: Final = 300
#: The most of a Constraint's title (first description line) the judge reads.
MAX_TITLE_CHARS: Final = 200
#: The most of a label or a Project's rendered name a constraint line carries.
MAX_LABEL_CHARS: Final = 40
MAX_PROJECT_CHARS: Final = 120
#: The most of the subject the judge reads.
MAX_SUBJECT_CHARS: Final = 300
#: The bound on the whole user prompt. Every part before the body is bounded above
#: (five lines of at most label, project, title and status, plus the subject), so
#: the worst case still leaves the whole cut body inside it: the runtime's cut at
#: this bound never reaches the email text.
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
    #: Linked only by participants, to more Projects than the cap.
    TOO_MANY_PROJECTS = "too_many_projects"
    #: Linked only by participants, and no shown Constraint reaches the minimum score.
    NO_CLOSE_CONSTRAINT = "no_close_constraint"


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
    project: ProjectLabel | None = None

    def line(self) -> str:
        status = (self.status or "")[:MAX_STATUS_CHARS]
        title = self.title[:MAX_TITLE_CHARS]
        where = (
            f" [{self.project.render()[:MAX_PROJECT_CHARS]}]" if self.project is not None else ""
        )
        return f"- {self.label[:MAX_LABEL_CHARS]}{where}: {title} | latest status: {status}"


def distinct_labels(codes: Sequence[str]) -> list[str]:
    """One answerable label per shown Constraint, in order, never two alike.

    A code is stripped and cut to `MAX_LABEL_CHARS` (the judge's answer is stripped
    the same way, `relevant_labels`); a blank one becomes `C`. Codes repeat across
    Projects (two Projects may each have a `PRMT.08`), so a label already taken is
    shown as `<code>#2`, `<code>#3` and so on, skipping any suffix a real code
    already holds: the judge answers with the label, and a label names exactly one
    Constraint.
    """
    taken: set[str] = set()
    labels: list[str] = []
    for code in codes:
        base = " ".join(code.split())[: MAX_LABEL_CHARS - 4] or "C"
        label, n = base, 1
        while label in taken:
            n += 1
            label = f"{base}#{n}"
        taken.add(label)
        labels.append(label)
    return labels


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


def judge_system_prompt(
    projects: Sequence[ProjectLabel], others: Sequence[ProjectLabel] = ()
) -> str:
    """The prompt-v2.1 instruction for the linked Projects, naming others it must not take.

    With one Project the text is prompt v2's. With more, it lists them, says each
    constraint names its Project, and that mail about a different Project than the
    constraint's is not relevant, so the nearest Constraints, not the participant
    list, decide the Project.
    """
    if not projects:
        raise ValueError("a judge prompt names at least one project")
    named = [other.render() for other in others[:MAX_OTHER_PROJECTS]]
    other_projects = (
        f"mail about other projects such as {', '.join(named)}"
        if named
        else "mail about other projects"
    )
    if len(projects) == 1:
        scope = f"for {projects[0].render()} against its log of open constraints"
        different = ""
    else:
        listed = "; ".join(project.render() for project in projects)
        scope = (
            f"for these projects: {listed}; against their logs of open constraints, "
            "each listed constraint naming its project in brackets"
        )
        different = "mail about a different project than the constraint's is not relevant; "
    return (
        f"You triage construction-project email {scope} "
        "(open constraints are things blocking or at risk of blocking work). "
        "For each listed constraint, decide whether the email MATERIALLY concerns THAT "
        "SPECIFIC constraint: it reports progress, a decision, a date, a problem, a request, "
        "approval or a deliverable for the exact issue the constraint describes. "
        "Not relevant: a different issue on the same topic or trade (e.g. an RFI that merely "
        "has GMP in its number is not about the GMP agreement; a fence permit is not the "
        "master permit); passing mentions; meeting scheduling, invitations or acceptances; "
        f"{different}{other_projects}; newsletters; status logs or digests restating many "
        "items. "
        "Most emails concern none of the listed constraints. When unsure, leave it out. "
        'Answer only JSON: {"relevant": ["<code>", ...]} using the codes given, or '
        '{"relevant": []}.'
    )


def judge_user_prompt(
    candidates: Sequence[JudgeCandidate], *, subject: str | None, body: str | None
) -> str:
    """The constraints shown and the message itself, its body cleaned and cut."""
    listing = "\n".join(candidate.line() for candidate in candidates[:TOP_K])
    text = clean_mail_text(body or "")[:MAX_BODY_CHARS]
    heading = " ".join((subject or "").split())[:MAX_SUBJECT_CHARS]
    return f"Constraints:\n{listing}\n\nEmail subject: {heading}\nEmail text:\n{text}"


def relevant_labels(output: Mapping[str, object]) -> tuple[str, ...] | None:
    """The labels the judge answered, in order and once each; `None` when malformed."""
    raw = output.get("relevant")
    if not isinstance(raw, list) or not all(isinstance(label, str) for label in raw):
        return None
    return tuple(dict.fromkeys(label.strip() for label in raw if label.strip()))

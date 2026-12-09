"""PREPLOOP WP5/WP6: gap subjects, lessons, promotion, auto-revert and the ranking rule.

Pure domain: nothing here persists, mints an identifier, reads a clock or calls
a model. The application (`application.prep_lessons`) reads the settled runs and
writes the lesson store; the `prep_lessons` cycle step runs the gap search.

**Settled runs only.** Gaps and lessons come from a run whose reconciliation
(`prep_reconcile_v1`) is `settled` -- by `agreement`, `single_grader` or an
`operator_ruling` -- and only from the grades `reconciled_grades` picks. A
`sealed` or `disputed` run yields nothing until it settles or is ruled.

**Gap subjects** (rule `prep_gaps_v1`): every unanticipated topic of the
reconciled grades (topics whose spans start within `SPAN_AGREEMENT_SECONDS` of
each other are one subject; local first) and every item whose settled verdict
is `not_covered`, at most `MAX_GAP_SUBJECTS` per run. A subject's **terms** are
normalized tokens (`TERM_PATTERN`, at most 64 characters) that occur in a
validated source: for a topic, the tokens of the topic that also occur in the
transcript lines its spans name; for an item, the identifiers its title names
(`prep_identifiers_v1`). Nothing else ever becomes a term.

**Lessons** (rule `prep_lessons_v1`), deterministic, no model call:

Rule table:

* an unanticipated topic with at least one term -> `require_topic`,
  `{"terms": [...]}` (1..4), evidence the topic's span;
* a my-pa or SharePoint find for a subject with terms -> `boost_term`,
  `{"term": its first term}`, evidence the find;
* a SharePoint find for any subject -> `prefer_source`, `{"source": {"side":
  "sharepoint", "url", "drive_item_id"?}}`, evidence the find;
* an expected item settled `not_covered` in a run whose settled usefulness is
  at most 2 -> `drop_item_kind`, `{"item_kind": kind}`, evidence the transcript
  span it was absent from; and for each identifier its title names
  `demote_term`, `{"term": identifier}`, the same evidence.

A lesson's scope is the run's most specific one: `series` (the Meeting's
series), else `project`, else `attendee_set` (the digest of the attendees other
than the owner), else `global`. Payloads are structured, never free text
(`validate_payload`); nothing a lesson stores is rendered into prep as prose.
Every lesson holds at least one grade id and one evidence ref (AC5.1; the
database CHECKs it too).

**Promotion** (Q-4): `shadow -> active` when an evidence entry rests on a run
both graders agreed on (`agreed`: both kinds graded it, it did not settle
`single_grader`, and both agree on the underlying verdict -- the same item
`not_covered`, or topics at spans within a minute of each other), or when the
evidence spans at least 2 distinct Meetings of the scope (recurrence). After an
auto-revert only evidence resting on a grade id the lesson did not hold when it
was reverted counts (the veto's rule): a re-search of an old run, or a report
filed late on an old run, never re-promotes it.

**SharePoint sources.** A `prefer_source` URL is https on a `*.sharepoint.com`
host (`sharepoint_url_allowed`; SharePoint Online serves every tenant there),
with no user info or port; anything else never becomes a lesson.

**Auto-revert** (AC6.3): an `active` lesson applied to at least
`DEFAULT_REVERT_MIN_RUNS` settled runs is compared with the last at most
`REVERT_BASELINE_MAX` settled runs of its scope that started before it was
activated (at least `REVERT_BASELINE_MIN`); a mean recall or precision lower by
`DEFAULT_REVERT_METRIC_DROP` or more, or a mean usefulness lower by
`DEFAULT_REVERT_USEFUL_DROP` or more, sends it back to `shadow`.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Final

from my_pa.domain.common.time import format_rfc3339
from my_pa.domain.meeting.prep import PrepItemKind
from my_pa.domain.meeting.prep_plan import RecordSource, record_identifier_occurrences
from my_pa.domain.meeting.prep_review import (
    GraderKind,
    Span,
    StoredGrade,
    Verdict,
)
from my_pa.domain.search.semantic_sources import chunk_transcript

__all__ = [
    "BACKTEST_RULE",
    "DEFAULT_LESSON_CAP_PER_SCOPE",
    "DEFAULT_LESSON_TTL_DAYS",
    "DEFAULT_REVERT_METRIC_DROP",
    "DEFAULT_REVERT_MIN_RUNS",
    "DEFAULT_REVERT_USEFUL_DROP",
    "GAPS_RULE",
    "GLOBAL_SCOPE_KEY",
    "LESSONS_RULE",
    "LESSONS_WRITER",
    "MAX_GAP_SUBJECTS",
    "MAX_HELD_GRADE_IDS",
    "MAX_LESSON_EVIDENCE",
    "MAX_LESSON_GRADE_IDS",
    "MAX_REPORT_FINDS",
    "MAX_SHAREPOINT_URL_CHARACTERS",
    "MAX_TERMS",
    "RANK_RULE",
    "REVERT_BASELINE_MAX",
    "REVERT_BASELINE_MIN",
    "SHAREPOINT_HOST_SUFFIX",
    "SHAREPOINT_URL_RULE",
    "TERM_PATTERN",
    "Candidate",
    "Evidence",
    "GapFind",
    "GapSubject",
    "LessonEventKind",
    "LessonKind",
    "LessonPayloadError",
    "LessonScope",
    "LessonStatus",
    "RevertThresholds",
    "SettledRun",
    "SubjectKind",
    "attendee_key",
    "counted_after_revert",
    "derive_candidates",
    "gap_queries",
    "gap_subjects",
    "lesson_identity",
    "mean_metrics",
    "normalized_tokens",
    "promotion_due",
    "rank_by_terms",
    "revert_reason",
    "sharepoint_url_allowed",
    "transcript_range",
    "valid_term",
    "validate_payload",
    "weakest_first",
]

LESSONS_RULE: Final = "prep_lessons_v1"
GAPS_RULE: Final = "prep_gaps_v1"
RANK_RULE: Final = "prep_rank_lessons_v1"
BACKTEST_RULE: Final = "prep_backtest_v1"
#: `MY_PA_PREP_LESSON_TTL_DAYS` and `MY_PA_PREP_LESSON_CAP_PER_SCOPE` defaults.
DEFAULT_LESSON_TTL_DAYS: Final = 90
DEFAULT_LESSON_CAP_PER_SCOPE: Final = 12
#: Auto-revert (AC6.3) defaults: `MY_PA_PREP_LESSON_REVERT_MIN_RUNS`,
#: `..._METRIC_DROP` (recall or precision) and `..._USEFUL_DROP`.
DEFAULT_REVERT_MIN_RUNS: Final = 3
DEFAULT_REVERT_METRIC_DROP: Final = 0.15
DEFAULT_REVERT_USEFUL_DROP: Final = 1.0
REVERT_BASELINE_MAX: Final = 5
REVERT_BASELINE_MIN: Final = 2
#: The most gap subjects of one run, finds kept per subject, finds one report holds.
MAX_GAP_SUBJECTS: Final = 20
MAX_FINDS_PER_SUBJECT: Final = 5
MAX_REPORT_FINDS: Final = 20
#: The most terms a `require_topic` holds; the longest term.
MAX_TERMS: Final = 4
MAX_TERM_CHARACTERS: Final = 64
#: The most grade ids and evidence refs one lesson keeps (newest kept).
MAX_LESSON_GRADE_IDS: Final = 50
#: D-3: the bound of a lesson's `held_grade_ids`. A pass reads at most 300 runs
#: (`MAX_LESSON_RUNS`), each with a handful of reconciled grades, so every grade
#: id a pass can still derive evidence from fits well inside it. A confirmation
#: that would exceed it ends the lesson (`dropped`, `held_overflow`) holding the
#: newest ids, rather than keeping a live lesson with fewer consumed ids.
MAX_HELD_GRADE_IDS: Final = 2000
MAX_LESSON_EVIDENCE: Final = 50
#: Two graders' topics agree when their spans start within this many seconds.
SPAN_AGREEMENT_SECONDS: Final = 60
#: A settled usefulness at or below this makes a missed item's kind a lesson.
LOW_USEFULNESS: Final = 2
GLOBAL_SCOPE_KEY: Final = "global"
#: The actor of every event the cycle step appends.
LESSONS_WRITER: Final = "my_pa:prep_lessons"
#: A term: a lower-case token, at most 64 characters (the DB CHECKs the same).
TERM_PATTERN: Final = r"^[a-z0-9][a-z0-9._:#/-]{0,63}$"
_TERM: Final = re.compile(TERM_PATTERN)
_TOKEN: Final = re.compile(r"[a-z0-9][a-z0-9._:#/-]*")
_STOPWORDS: Final = frozenset(
    {
        "the", "and", "for", "are", "was", "were", "but", "not", "you", "your", "our",
        "with", "this", "that", "from", "have", "has", "had", "will", "would", "can",
        "could", "should", "about", "into", "onto", "over", "under", "they", "them",
        "their", "there", "then", "than", "what", "when", "where", "which", "who",
        "how", "all", "any", "its", "it's", "also", "just", "out", "off", "too", "very",
        "some", "more", "most", "such", "one", "two", "get", "got", "yes", "okay",
        "speaker", "meeting", "discussion", "discussed", "topic", "update", "status",
    }
)  # fmt: skip


class LessonScope(StrEnum):
    SERIES = "series"
    PROJECT = "project"
    ATTENDEE_SET = "attendee_set"
    GLOBAL = "global"


class LessonKind(StrEnum):
    REQUIRE_TOPIC = "require_topic"
    BOOST_TERM = "boost_term"
    DEMOTE_TERM = "demote_term"
    PREFER_SOURCE = "prefer_source"
    DROP_ITEM_KIND = "drop_item_kind"


class LessonStatus(StrEnum):
    SHADOW = "shadow"
    ACTIVE = "active"
    VETOED = "vetoed"
    EXPIRED = "expired"


#: The statuses a lesson is still live in (one live lesson per identity).
LIVE_STATUSES: Final = (LessonStatus.SHADOW, LessonStatus.ACTIVE)


class LessonEventKind(StrEnum):
    CREATED = "created"
    CONFIRMED = "confirmed"
    PROMOTED = "promoted"
    VETOED = "vetoed"
    EXPIRED = "expired"
    DROPPED = "dropped"
    REVERTED = "reverted"


class SubjectKind(StrEnum):
    NOT_COVERED_ITEM = "not_covered_item"
    UNANTICIPATED_TOPIC = "unanticipated_topic"


class LessonPayloadError(ValueError):
    """A lesson payload that is not one of the structured shapes (never stored)."""


def _canonical(document: object) -> str:
    return json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


# --------------------------------------------------------------------- terms


def valid_term(value: object) -> bool:
    """A normalized token: lower case, no space, at most 64 characters."""
    return isinstance(value, str) and _TERM.match(value) is not None


def normalized_tokens(text: str) -> list[str]:
    """The distinct normalized tokens of `text`, in order (stopwords and short words out)."""
    found: list[str] = []
    seen: set[str] = set()
    for match in _TOKEN.finditer(text.casefold()):
        token = match.group(0).rstrip("._:#/-")
        if not token or token in _STOPWORDS or token in seen:
            continue
        if len(token) < 3 and not token.isdigit():
            continue
        if not valid_term(token):
            continue
        seen.add(token)
        found.append(token)
    return found


def _span_tokens(transcript_text: str, spans: Sequence[Span]) -> frozenset[str]:
    """The tokens of the transcript lines whose stamps lie inside any of `spans`."""
    tokens: set[str] = set()
    for line, locator in chunk_transcript(transcript_text, limit=1):
        seconds = int(str(locator["start_seconds"]))
        if any(span.start_seconds <= seconds <= span.end_seconds for span in spans):
            tokens.update(normalized_tokens(line))
    return frozenset(tokens)


def _title_identifiers(title: str) -> list[str]:
    found: list[str] = []
    for occurrence in record_identifier_occurrences(title, RecordSource.NOTES):
        if valid_term(occurrence.identifier) and occurrence.identifier not in found:
            found.append(occurrence.identifier)
    return found


def attendee_key(emails: Iterable[str]) -> str | None:
    """The `attendee_set` scope key of a Meeting's other attendees, or `None` when none."""
    folded = sorted({email.strip().casefold() for email in emails if email.strip()})
    if not folded:
        return None
    return "as_" + _digest(*folded)[:24]


# ----------------------------------------------------------------- payloads


SHAREPOINT_HOST_SUFFIX: Final = ".sharepoint.com"
#: The one rule for a `prefer_source` URL, shared verbatim by the database CHECK
#: (`a_prep_lesson_payload_is_structured`, as `'^' || SHAREPOINT_URL_RULE || '$'`)
#: and `sharepoint_url_allowed` (`re.fullmatch`), so the two can never disagree
#: (D-1). Every character class is an explicit ASCII range, matched on the raw
#: URL with no case folding: `https://`, one or more `[A-Za-z0-9-]` labels, then
#: `sharepoint.com` in any ASCII case, then nothing or a `/`, `?` or `#` and
#: printable ASCII only (`!`..`~`: no space, no control, no non-ASCII). A U+212A
#: KELVIN SIGN (which lower-cases to `k`), U+0130 or U+017F, user info, a port and
#: a trailing dot are all refused before anything folds case.
SHAREPOINT_URL_RULE: Final = (
    r"https://[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*"
    r"\.[Ss][Hh][Aa][Rr][Ee][Pp][Oo][Ii][Nn][Tt]\.[Cc][Oo][Mm]"
    r"([/?#][!-~]*)?"
)
MAX_SHAREPOINT_URL_CHARACTERS: Final = 2048
_SHAREPOINT_URL: Final = re.compile(SHAREPOINT_URL_RULE)


def sharepoint_url_allowed(url: object) -> bool:
    """Whether `url` matches `SHAREPOINT_URL_RULE` exactly, at most 2048 characters."""
    return (
        isinstance(url, str)
        and 1 <= len(url) <= MAX_SHAREPOINT_URL_CHARACTERS
        and _SHAREPOINT_URL.fullmatch(url) is not None
    )


def _sharepoint_source(raw: object) -> dict[str, object]:
    if not isinstance(raw, Mapping) or set(raw) - {"side", "url", "drive_item_id"}:
        raise LessonPayloadError("prefer_source")
    if raw.get("side") != "sharepoint":
        raise LessonPayloadError("prefer_source")
    url = raw.get("url")
    if not isinstance(url, str) or not sharepoint_url_allowed(url):
        raise LessonPayloadError("prefer_source")
    source: dict[str, object] = {"side": "sharepoint", "url": url}
    drive_item_id = raw.get("drive_item_id")
    if drive_item_id is not None:
        if (
            not isinstance(drive_item_id, str)
            or not 1 <= len(drive_item_id) <= 256
            or any(c.isspace() for c in drive_item_id)
        ):
            raise LessonPayloadError("prefer_source")
        source["drive_item_id"] = drive_item_id
    return source


def validate_payload(kind: LessonKind, payload: object) -> dict[str, object]:
    """The canonical payload of a lesson of `kind`, or `LessonPayloadError` (never free text).

    `require_topic`: 1..4 distinct terms. `boost_term`/`demote_term`: one term.
    `prefer_source`: a stored SharePoint ref (an https `*.sharepoint.com` URL,
    optional drive item id).
    `drop_item_kind`: one of the eight item kinds. A term is `TERM_PATTERN`: a
    sentence, an instruction or anything with a space is refused.
    """
    if not isinstance(payload, Mapping):
        raise LessonPayloadError(kind.value)
    if kind is LessonKind.REQUIRE_TOPIC:
        terms = payload.get("terms")
        if set(payload) != {"terms"} or not isinstance(terms, list | tuple):
            raise LessonPayloadError(kind.value)
        if not 1 <= len(terms) <= MAX_TERMS or len(set(terms)) != len(terms):
            raise LessonPayloadError(kind.value)
        if not all(valid_term(term) for term in terms):
            raise LessonPayloadError(kind.value)
        return {"terms": list(terms)}
    if kind in (LessonKind.BOOST_TERM, LessonKind.DEMOTE_TERM):
        if set(payload) != {"term"} or not valid_term(payload.get("term")):
            raise LessonPayloadError(kind.value)
        return {"term": payload["term"]}
    if kind is LessonKind.PREFER_SOURCE:
        if set(payload) != {"source"}:
            raise LessonPayloadError(kind.value)
        return {"source": _sharepoint_source(payload.get("source"))}
    if set(payload) != {"item_kind"} or payload.get("item_kind") not in {
        item.value for item in PrepItemKind
    }:
        raise LessonPayloadError(kind.value)
    return {"item_kind": payload["item_kind"]}


def lesson_identity(scope: LessonScope, scope_key: str, kind: LessonKind, payload: object) -> str:
    """The SHA-256 naming one lesson: its scope, kind and canonical payload."""
    return _digest(LESSONS_RULE, scope.value, scope_key, kind.value, _canonical(payload))


def lesson_terms(kind: str, payload: Mapping[str, object]) -> tuple[str, ...]:
    """The terms a lesson's payload holds (empty for a source or an item kind)."""
    if kind == LessonKind.REQUIRE_TOPIC.value:
        terms = payload.get("terms")
        return tuple(str(t) for t in terms) if isinstance(terms, list) else ()
    if kind in (LessonKind.BOOST_TERM.value, LessonKind.DEMOTE_TERM.value):
        return (str(payload.get("term")),)
    return ()


# ----------------------------------------------------------------- settled runs


@dataclass(frozen=True, slots=True)
class RunItem:
    """One item of a settled run, as gap search and lessons see it."""

    item_id: str
    ordinal: int
    kind: str
    title: str
    expected_discussion: bool


@dataclass(frozen=True, slots=True)
class SettledRun:
    """A run whose reconciliation settled, with the grades it settled on."""

    run_id: str
    meeting_id: str
    meeting_start: datetime
    transcript_id: str
    settled_by: str
    #: Every scope the Meeting is in, most specific first; `scopes[0]` owns its lessons.
    scopes: tuple[tuple[LessonScope, str], ...]
    items: tuple[RunItem, ...]
    verdicts: Mapping[str, Verdict]
    #: The grades `reconciled_grades` picked (the only grades a lesson rests on).
    grades: tuple[StoredGrade, ...]
    metrics: Mapping[str, object]
    plan_id: str | None = None
    plan_version: int | None = None

    @property
    def grade_ids(self) -> tuple[str, ...]:
        return tuple(sorted(grade.grade_id for grade in self.grades))

    @property
    def graded_at(self) -> datetime:
        return max(grade.created_at for grade in self.grades)

    @property
    def grades_key(self) -> str:
        """The (grades, settlement) version a gap search is keyed on."""
        return _digest(GAPS_RULE, self.settled_by, *self.grade_ids)

    @property
    def usefulness(self) -> float | None:
        value = self.metrics.get("usefulness")
        return float(value) if isinstance(value, int | float) else None

    @property
    def both_graded(self) -> bool:
        kinds = {grade.grader_kind for grade in self.grades}
        return kinds >= {GraderKind.LOCAL_JUDGE, GraderKind.CLIENT} and (
            self.settled_by != "single_grader"
        )


@dataclass(frozen=True, slots=True)
class GapSubject:
    """One gap of a settled run: a missed item or an unanticipated topic."""

    subject_key: str
    kind: SubjectKind
    #: The query text: the item title or the topic (record text: never a lesson payload).
    text: str
    terms: tuple[str, ...]
    spans: tuple[Span, ...]
    agreed: bool
    item_id: str | None = None
    item_kind: str | None = None
    expected: bool = False

    def document(self, *, text: bool, terms: bool | None = None) -> dict[str, object]:
        """The subject as JSON; `text`/`terms` False withhold the record-derived parts.

        `terms` defaults to `text`. Withheld, a topic's terms (tokens of the
        transcript lines its spans name) are `None`; an item's terms (the
        identifiers its plan title names) are not transcript text and stay.
        """
        show_terms = text if terms is None else terms
        return {
            "subject_key": self.subject_key,
            "kind": self.kind.value,
            "text": self.text if text else None,
            "terms": list(self.terms) if show_terms or not self.transcript_derived else None,
            "spans": [span.document() for span in self.spans],
            "item_id": self.item_id,
            "item_kind": self.item_kind,
            "agreed": self.agreed,
        }

    @property
    def transcript_derived(self) -> bool:
        """A topic's terms are transcript tokens (N-2); an item's are its title's identifiers."""
        return self.kind is SubjectKind.UNANTICIPATED_TOPIC


def _near(left: Sequence[Span], right: Sequence[Span]) -> bool:
    return any(
        abs(a.start_seconds - b.start_seconds) <= SPAN_AGREEMENT_SECONDS
        for a in left
        for b in right
    )


_IMPORTANCE_ORDER: Final[Mapping[str, int]] = MappingProxyType({"high": 0, "medium": 1, "low": 2})


def gap_subjects(run: SettledRun, transcript_text: str) -> tuple[GapSubject, ...]:
    """The run's gap subjects (module doc), topics first, at most `MAX_GAP_SUBJECTS`."""
    ordered = sorted(
        run.grades,
        key=lambda g: (g.grader_kind is not GraderKind.LOCAL_JUDGE, g.created_at, g.grade_id),
    )
    merged: list[tuple[str, list[Span], set[GraderKind], int]] = []
    texts: list[list[str]] = []
    for grade in ordered:
        for topic in grade.unanticipated:
            spans = list(topic.spans)
            held = next(
                (index for index, entry in enumerate(merged) if _near(entry[1], spans)), None
            )
            rank = _IMPORTANCE_ORDER.get(topic.importance.value, 1)
            if held is None:
                merged.append((topic.topic, spans, {grade.grader_kind}, rank))
                texts.append([topic.topic])
                continue
            text, held_spans, kinds, held_rank = merged[held]
            merged[held] = (
                text,
                sorted({*held_spans, *spans}),
                kinds | {grade.grader_kind},
                min(held_rank, rank),
            )
            texts[held].append(topic.topic)
    subjects: list[GapSubject] = []
    for (text, spans, kinds, _rank), phrasings in sorted(
        zip(merged, texts, strict=True), key=lambda pair: (pair[0][3], pair[0][1][0])
    ):
        allowed = _span_tokens(transcript_text, spans)
        terms: list[str] = []
        for phrasing in phrasings:
            for token in normalized_tokens(phrasing):
                if token in allowed and token not in terms:
                    terms.append(token)
        agreed = run.both_graded and kinds >= {GraderKind.LOCAL_JUDGE, GraderKind.CLIENT}
        key = _digest(
            GAPS_RULE,
            run.run_id,
            SubjectKind.UNANTICIPATED_TOPIC.value,
            str(spans[0].start_seconds),
        )
        subjects.append(
            GapSubject(
                subject_key="gs_" + key[:20],
                kind=SubjectKind.UNANTICIPATED_TOPIC,
                text=text,
                terms=tuple(terms[:MAX_TERMS]),
                spans=tuple(spans[:5]),
                agreed=agreed,
            )
        )
    for item in sorted(run.items, key=lambda entry: entry.ordinal):
        if run.verdicts.get(item.item_id) is not Verdict.NOT_COVERED:
            continue
        agreed = run.both_graded and all(
            any(
                verdict.item_id == item.item_id and verdict.verdict is Verdict.NOT_COVERED
                for verdict in grade.verdicts
            )
            for grade in run.grades
        )
        key = _digest(GAPS_RULE, run.run_id, SubjectKind.NOT_COVERED_ITEM.value, item.item_id)
        subjects.append(
            GapSubject(
                subject_key="gs_" + key[:20],
                kind=SubjectKind.NOT_COVERED_ITEM,
                text=item.title,
                terms=tuple(_title_identifiers(item.title)[:MAX_TERMS]),
                spans=(),
                agreed=agreed,
                item_id=item.item_id,
                item_kind=item.kind,
                expected=item.expected_discussion,
            )
        )
    return tuple(subjects[:MAX_GAP_SUBJECTS])


_SUBJECT_DOC_TYPES: Final = ("meeting_minutes", "correspondence", "drawing", "rfi", "submittal")
_SUBJECT_WHY: Final[Mapping[SubjectKind, str]] = MappingProxyType(
    {
        SubjectKind.NOT_COVERED_ITEM: "a prep item the meeting did not discuss: was it findable?",
        SubjectKind.UNANTICIPATED_TOPIC: (
            "a topic the meeting discussed that the prep missed: was it findable before?"
        ),
    }
)


def gap_queries(
    run_id: str,
    subjects: Sequence[GapSubject],
    *,
    meeting_start: datetime,
    project_number: str | None,
    text: bool,
) -> list[dict[str, object]]:
    """One deterministic SharePoint query per subject (rule `prep_gaps_v1`).

    The query text is the subject's text when the caller may read record text
    (N-4), else the identifiers an item's title names; a topic's terms are
    transcript tokens, so without the grant a topic yields no query (N-2), nor
    does a subject with no text. Only documents modified before the Meeting
    started answer the question.
    """
    queries: list[dict[str, object]] = []
    for subject in subjects:
        if text:
            words = subject.text
        elif subject.transcript_derived:
            continue
        else:
            words = " ".join(subject.terms)
        words = " ".join(words.split())[:200]
        if not words:
            continue
        if project_number:
            words = f"{words} {project_number}"
        digest = _digest(GAPS_RULE, run_id, subject.subject_key)
        queries.append(
            {
                "query_id": f"gq_{digest[:16]}",
                "subject_key": subject.subject_key,
                "text": words,
                "expected_doc_types": list(_SUBJECT_DOC_TYPES),
                "modified_before": format_rfc3339(meeting_start),
                "why": _SUBJECT_WHY[subject.kind],
            }
        )
    return queries


def gap_query_ids(run_id: str, subjects: Sequence[GapSubject]) -> dict[str, str]:
    """Every subject's query id (whatever the text), so a report can cite any of them."""
    return {
        f"gq_{_digest(GAPS_RULE, run_id, subject.subject_key)[:16]}": subject.subject_key
        for subject in subjects
    }


# ----------------------------------------------------------------- derivation


@dataclass(frozen=True, slots=True)
class GapFind:
    """One find for a subject: my-pa's (an indexed record) or a client's SharePoint one."""

    side: str  # "my_pa" | "sharepoint"
    record_id: str  # the gap search's or the report's id
    index: int
    subject_key: str
    ref: Mapping[str, object]
    found_at: datetime


@dataclass(frozen=True, slots=True)
class Evidence:
    """One evidence entry of a lesson: a transcript span or a find, with its provenance."""

    kind: str  # "span" | "find"
    ref: Mapping[str, object]
    run_id: str
    meeting_id: str
    meeting_start: datetime
    graded_at: datetime
    grade_ids: tuple[str, ...]
    agreed: bool

    @property
    def key(self) -> str:
        return _digest(self.kind, _canonical(dict(self.ref)))

    def document(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "ref": dict(self.ref),
            "run_id": self.run_id,
            "meeting_id": self.meeting_id,
            "meeting_start_at": format_rfc3339(self.meeting_start),
            "graded_at": format_rfc3339(self.graded_at),
            "grade_ids": list(self.grade_ids),
            "agreed": self.agreed,
        }

    @classmethod
    def from_document(cls, raw: Mapping[str, object]) -> Evidence:
        ref = raw.get("ref")
        grade_ids = raw.get("grade_ids")
        return cls(
            kind=str(raw.get("kind")),
            ref=dict(ref) if isinstance(ref, Mapping) else {},
            run_id=str(raw.get("run_id")),
            meeting_id=str(raw.get("meeting_id")),
            meeting_start=datetime.fromisoformat(str(raw.get("meeting_start_at"))),
            graded_at=datetime.fromisoformat(str(raw.get("graded_at"))),
            grade_ids=tuple(str(g) for g in grade_ids) if isinstance(grade_ids, list) else (),
            agreed=bool(raw.get("agreed")),
        )


@dataclass(frozen=True, slots=True)
class Candidate:
    """One lesson a settled run supports: its identity, payload and evidence."""

    scope: LessonScope
    scope_key: str
    kind: LessonKind
    payload: Mapping[str, object]
    evidence: tuple[Evidence, ...]

    @property
    def identity(self) -> str:
        return lesson_identity(self.scope, self.scope_key, self.kind, dict(self.payload))


def transcript_range(transcript_text: str) -> Span | None:
    """The first to the last stamped line of a transcript (absent-topic evidence)."""
    stamps = [
        int(str(locator["start_seconds"]))
        for _line, locator in chunk_transcript(transcript_text, limit=1)
    ]
    return Span(min(stamps), max(stamps)) if stamps else None


def derive_candidates(
    run: SettledRun,
    subjects: Sequence[GapSubject],
    finds: Sequence[GapFind],
    *,
    whole: Span | None,
) -> list[Candidate]:
    """The rule table of `prep_lessons_v1` (module doc) applied to one settled run.

    `whole` is the transcript's stamped range (`transcript_range`), the
    evidence an expected item was absent from the whole Meeting.
    """
    if not run.grades or not run.scopes:
        return []
    scope, scope_key = run.scopes[0]
    found: list[Candidate] = []

    def evidence(kind: str, ref: Mapping[str, object], agreed: bool) -> Evidence:
        return Evidence(
            kind=kind,
            ref=ref,
            run_id=run.run_id,
            meeting_id=run.meeting_id,
            meeting_start=run.meeting_start,
            graded_at=run.graded_at,
            grade_ids=run.grade_ids,
            agreed=agreed,
        )

    def add(kind: LessonKind, payload: Mapping[str, object], entry: Evidence) -> None:
        try:
            canonical = validate_payload(kind, payload)
        except LessonPayloadError:
            return  # never stored
        found.append(Candidate(scope, scope_key, kind, canonical, (entry,)))

    usefulness = run.usefulness
    for subject in subjects:
        if subject.kind is SubjectKind.UNANTICIPATED_TOPIC and subject.terms and subject.spans:
            span = Span(subject.spans[0].start_seconds, subject.spans[-1].end_seconds)
            add(
                LessonKind.REQUIRE_TOPIC,
                {"terms": list(subject.terms)},
                evidence(
                    "span",
                    {"transcript_id": run.transcript_id, **span.document()},
                    subject.agreed,
                ),
            )
        if (
            subject.kind is SubjectKind.NOT_COVERED_ITEM
            and subject.expected
            and usefulness is not None
            and usefulness <= LOW_USEFULNESS
            and whole is not None
        ):
            entry = evidence(
                "span",
                {"transcript_id": run.transcript_id, "absent": True, **whole.document()},
                subject.agreed,
            )
            add(LessonKind.DROP_ITEM_KIND, {"item_kind": subject.item_kind}, entry)
            for term in subject.terms:
                add(LessonKind.DEMOTE_TERM, {"term": term}, entry)
        for find in finds:
            if find.subject_key != subject.subject_key:
                continue
            entry = evidence(
                "find",
                {"side": find.side, "record_id": find.record_id, "index": find.index},
                subject.agreed,
            )
            if subject.terms:
                add(LessonKind.BOOST_TERM, {"term": subject.terms[0]}, entry)
            if find.side == "sharepoint":
                source = {"side": "sharepoint", "url": find.ref.get("url")}
                if find.ref.get("drive_item_id") is not None:
                    source["drive_item_id"] = find.ref.get("drive_item_id")
                add(LessonKind.PREFER_SOURCE, {"source": source}, entry)
    return found


def merge_candidates(candidates: Iterable[Candidate]) -> dict[str, Candidate]:
    """Candidates by identity, their evidence merged (each entry once, oldest first)."""
    merged: dict[str, Candidate] = {}
    for candidate in candidates:
        held = merged.get(candidate.identity)
        if held is None:
            merged[candidate.identity] = candidate
            continue
        entries = {entry.key: entry for entry in (*held.evidence, *candidate.evidence)}
        merged[candidate.identity] = Candidate(
            held.scope,
            held.scope_key,
            held.kind,
            held.payload,
            tuple(sorted(entries.values(), key=lambda e: (e.graded_at, e.key))),
        )
    return merged


# ----------------------------------------------------------------- promotion


def counted_after_revert(
    evidence: Sequence[Evidence], reverted_grade_ids: Iterable[str] | None
) -> list[Evidence]:
    """The evidence a reverted lesson may be re-promoted on (AC6.3, the veto's rule).

    `reverted_grade_ids` is every grade id the lesson held when it was last
    reverted (`None`: never reverted). An entry counts only if it rests on a
    grade id outside that set; an old run re-searched, or reported late, rests
    on the same grades and never counts.
    """
    if reverted_grade_ids is None:
        return list(evidence)
    held = frozenset(reverted_grade_ids)
    return [entry for entry in evidence if not set(entry.grade_ids) <= held]


def promotion_due(
    evidence: Sequence[Evidence], *, reverted_grade_ids: Iterable[str] | None
) -> bool:
    """Q-4: an agreed run, or the same miss at 2 distinct Meetings; after a revert,
    only evidence on grades the lesson did not hold then counts."""
    counted = counted_after_revert(evidence, reverted_grade_ids)
    if any(entry.agreed for entry in counted):
        return True
    return len({entry.meeting_id for entry in counted}) >= 2


def weakest_first(
    lessons: Sequence[tuple[str, int, datetime]],
) -> list[str]:
    """Lesson ids weakest first: fewest confirmations, oldest last confirmation, then id (AC5.4)."""
    return [
        lesson_id
        for lesson_id, _confirmations, _last in sorted(
            lessons, key=lambda entry: (entry[1], entry[2], entry[0])
        )
    ]


# ----------------------------------------------------------------- auto-revert


@dataclass(frozen=True, slots=True)
class RevertThresholds:
    min_runs: int = DEFAULT_REVERT_MIN_RUNS
    metric_drop: float = DEFAULT_REVERT_METRIC_DROP
    useful_drop: float = DEFAULT_REVERT_USEFUL_DROP


def mean_metrics(metrics: Sequence[Mapping[str, object]]) -> dict[str, float | int | None]:
    """The mean precision, recall and usefulness of settled runs (a missing value skipped)."""
    found: dict[str, float | int | None] = {"runs": len(metrics)}
    for name in ("precision", "recall", "usefulness"):
        values = [
            float(value)
            for entry in metrics
            if isinstance(value := entry.get(name), int | float) and not isinstance(value, bool)
        ]
        found[name] = round(sum(values) / len(values), 4) if values else None
    return found


def revert_reason(
    applied: Sequence[Mapping[str, object]],
    baseline: Sequence[Mapping[str, object]],
    thresholds: RevertThresholds,
) -> str | None:
    """AC6.3: the closed reason an active lesson goes back to shadow, or `None`."""
    if len(applied) < thresholds.min_runs or len(baseline) < REVERT_BASELINE_MIN:
        return None
    after = mean_metrics(applied)
    before = mean_metrics(baseline[-REVERT_BASELINE_MAX:])
    for name in ("recall", "precision"):
        was, now = before.get(name), after.get(name)
        if was is not None and now is not None and was - now >= thresholds.metric_drop:
            return f"{name}_drop"
    was, now = before.get("usefulness"), after.get("usefulness")
    if was is not None and now is not None and was - now >= thresholds.useful_drop:
        return "usefulness_drop"
    return None


# ----------------------------------------------------------------- ranking


def rank_by_terms(
    texts: Sequence[str], *, boost: Sequence[str], demote: Sequence[str]
) -> list[int]:
    """`prep_rank_lessons_v1`: indexes of `texts`, by +1 per boosted and -1 per demoted
    term each holds (stable: equal scores keep their order)."""
    boosted, demoted = set(boost), set(demote)

    def score(index: int) -> int:
        tokens = set(normalized_tokens(texts[index]))
        return len(tokens & boosted) - len(tokens & demoted)

    return sorted(range(len(texts)), key=lambda index: -score(index))


# ----------------------------------------------------------------- backtest


@dataclass(slots=True)
class BacktestTally:
    """Per-scope sums of a backtest (`prep_backtest_v1`)."""

    runs: int = 0
    baseline: list[dict[str, object]] = field(default_factory=list)
    with_lessons: list[dict[str, object]] = field(default_factory=list)

    def document(self) -> dict[str, object]:
        return {
            "runs": self.runs,
            "without_lessons": mean_metrics(self.baseline),
            "with_lessons": mean_metrics(self.with_lessons),
        }


def backtest_metrics(
    run: SettledRun, subjects: Sequence[GapSubject], lessons: Sequence[Candidate]
) -> dict[str, object]:
    """The run's precision and recall had `lessons` been applied (`prep_backtest_v1`).

    A `require_topic` predicts a topic: it hits an unanticipated subject sharing
    one of its terms (that subject counts as anticipated) and otherwise adds an
    expected item nobody discussed. A `drop_item_kind` removes the expected
    items of its kind. Term boosts, demotions and preferred sources change
    ranking and queries only, so they do not move these metrics.
    """
    expected = [item for item in run.items if item.expected_discussion]
    dropped = {
        str(lesson.payload.get("item_kind"))
        for lesson in lessons
        if lesson.kind is LessonKind.DROP_ITEM_KIND
    }
    kept = [item for item in expected if item.kind not in dropped]
    covered = sum(1 for item in kept if run.verdicts.get(item.item_id) is Verdict.COVERED)
    partial = sum(1 for item in kept if run.verdicts.get(item.item_id) is Verdict.PARTIAL)
    anticipated = sum(
        1
        for item in run.items
        if item.kind not in dropped
        and run.verdicts.get(item.item_id) in (Verdict.COVERED, Verdict.PARTIAL)
    )
    topics = [s for s in subjects if s.kind is SubjectKind.UNANTICIPATED_TOPIC]
    required = [lesson for lesson in lessons if lesson.kind is LessonKind.REQUIRE_TOPIC]
    hit_subjects: set[str] = set()
    misses = 0
    for lesson in required:
        terms = set(lesson_terms(lesson.kind.value, lesson.payload))
        hits = [s.subject_key for s in topics if terms & set(s.terms)]
        if hits:
            hit_subjects.update(hits)
        else:
            misses += 1
    hits_count = len(hit_subjects)
    predicted = len(kept) + hits_count + misses
    precision = round((covered + 0.5 * partial + hits_count) / predicted, 4) if predicted else None
    discussed = anticipated + len(topics)
    recall = round((anticipated + hits_count) / discussed, 4) if discussed else None
    return {"precision": precision, "recall": recall, "usefulness": run.usefulness}

"""Human-readable record citations (WP-CITE, operator rulings 2026-12-10 and 2026-12-11).

User-facing output never shows a bare my-pa record id. It shows
``[{id} | {human-readable}]``, which this module builds, and `find_bare_ids`
finds every id that is *not* inside such a citation. Native ids are unchanged
everywhere else.

**The human-readable part** is ``{label}_{field}_{field}...``:

* ``_`` separates fields, never ``-``;
* inside a field, ``\\`` is written ``\\\\`` first, then ``|`` is ``\\|`` and
  ``[`` / ``]`` are ``\\[`` / ``\\]``; a newline, tab or other control character
  is one space (`escape_field`). Values are otherwise verbatim;
* a date is ``mm/dd/yy`` and a time ``hh:mm`` (24-hour), both in
  ``America/New_York`` (`eastern_date`, `eastern_time`);
* a field with no value is ``unknown`` (`MISSING`).

**Length.** A human-readable part over `MAX_HUMAN_CHARS` characters is cut at a
field boundary: the longest text field is shortened (to the next longest, so
long fields shrink evenly) and ends in ``…``, again until the part fits; date
and time fields are never cut.

**One table.** `CITATION_FORMATS` holds every format keyed by `IdKind`, so a
later change to one format is a one-line edit with its golden test.
`INTERNAL_ONLY` names every kind that is never cited to the user; a test keeps
the two a partition of `IdKind`. Every format is the operator's (2026-12-10 and
2026-12-11; the last four labelled defaults approved in corrective cycle 1).

**Files** cite as ``[file: {url}]`` (`file_citation`): a safe canonical URL,
never a ticket, temporary or token URL; the caller supplies only such a URL.

Pure and dependency-free (the standard library's `zoneinfo` only).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Final
from zoneinfo import ZoneInfo

from my_pa.domain.common.identifiers import IdKind

__all__ = [
    "BARE_ID",
    "CITATION_FORMATS",
    "ELLIPSIS",
    "INTERNAL_ONLY",
    "MAX_HUMAN_CHARS",
    "MISSING",
    "TIME_ZONE",
    "CitationEnforcement",
    "CitationFormat",
    "FieldKind",
    "FieldSpec",
    "citation",
    "cite",
    "eastern_date",
    "eastern_time",
    "escape_field",
    "file_citation",
    "find_bare_ids",
    "has_bare_ids",
    "human_readable",
]

#: Every date and time in a citation is shown in this zone.
TIME_ZONE: Final = ZoneInfo("America/New_York")
#: The longest human-readable part, in characters, before the length rule cuts it.
MAX_HUMAN_CHARS: Final = 240
#: What a cut field ends with.
ELLIPSIS: Final = "…"
#: What a field with no value shows.
MISSING: Final = "unknown"

_ESCAPES: Final = {"\\": "\\\\", "|": "\\|", "[": "\\[", "]": "\\]"}


def escape_field(value: str) -> str:
    """`value` with ``\\ | [ ]`` escaped and every control character (newline, tab) a space."""
    out: list[str] = []
    for character in value:
        if ord(character) < 0x20 or 0x7F <= ord(character) < 0xA0:
            out.append(" ")
        else:
            out.append(_ESCAPES.get(character, character))
    return "".join(out)


def _eastern(moment: datetime | date) -> datetime | date:
    if isinstance(moment, datetime):
        if moment.tzinfo is None or moment.utcoffset() is None:
            raise ValueError("a citation time must be timezone-aware")
        return moment.astimezone(TIME_ZONE)
    return moment


def eastern_date(moment: datetime | date) -> str:
    """``mm/dd/yy`` of `moment` in America/New_York (a `date` is shown as it is)."""
    return f"{_eastern(moment):%m/%d/%y}"


def eastern_time(moment: datetime) -> str:
    """``hh:mm`` (24-hour) of `moment` in America/New_York."""
    shown = _eastern(moment)
    if not isinstance(shown, datetime):
        raise ValueError("a citation time needs a datetime")
    return f"{shown:%H:%M}"


class CitationEnforcement(StrEnum):
    """`MY_PA_CITATION_ENFORCEMENT`: what a bare id in client-submitted content does.

    `refuse`: nothing is written and the answer is an `invalid_request`
    problem listing the offending ids with their citations; `warn` (the
    default): written, with the same list as a `citation_warning`; `off`: not
    scanned. Only a connected client's submission is scanned.
    """

    REFUSE = "refuse"
    WARN = "warn"
    OFF = "off"


class FieldKind(StrEnum):
    """How one field's value is rendered."""

    #: Free text: escaped, verbatim, the only kind the length rule may cut.
    TEXT = "text"
    #: ``mm/dd/yy`` in America/New_York; never cut.
    DATE = "date"
    #: ``hh:mm`` in America/New_York; never cut.
    TIME = "time"


@dataclass(frozen=True, slots=True)
class FieldSpec:
    """One field: the value's key in the resolved values, and how it renders."""

    key: str
    kind: FieldKind = FieldKind.TEXT
    #: A TEXT field's own cap (e.g. a knowledge statement's first 80 characters).
    max_chars: int | None = None


@dataclass(frozen=True, slots=True)
class CitationFormat:
    """``{label}_{field}_{field}...`` for one record kind."""

    label: str
    fields: tuple[FieldSpec, ...]


def _t(key: str, max_chars: int | None = None) -> FieldSpec:
    return FieldSpec(key, FieldKind.TEXT, max_chars)


def _d(key: str) -> FieldSpec:
    return FieldSpec(key, FieldKind.DATE)


def _h(key: str) -> FieldSpec:
    return FieldSpec(key, FieldKind.TIME)


def _f(label: str, *fields: FieldSpec) -> CitationFormat:
    return CitationFormat(label, fields)


#: Every citable kind and its format. The value keys are what the resolver
#: supplies (`application.citations`); a key it does not supply renders `MISSING`.
CITATION_FORMATS: Final[Mapping[IdKind, CitationFormat]] = MappingProxyType(
    {
        # Established or adopted by the operator (2026-12-10).
        IdKind.COMMUNICATION_MESSAGE: _f(
            "email", _t("subject"), _t("sender"), _d("sent_at"), _h("sent_at")
        ),
        IdKind.MEETING: _f("notes", _t("title"), _d("start_at"), _h("start_at")),
        IdKind.MEETING_TRANSCRIPT: _f("transcript", _t("title"), _d("start_at"), _h("start_at")),
        IdKind.TASK: _f("task", _t("title")),
        IdKind.INGEST_SNAPSHOT: _f(
            "pul", _t("project_number"), _t("report_name"), _d("published_on")
        ),
        IdKind.ENTITY: _f("entity", _t("display_name"), _t("entity_type")),
        # Approved by the operator 2026-12-11.
        IdKind.PROJECT: _f("project", _t("project_number"), _t("name")),
        IdKind.PROJECT_CONSTRAINT: _f("constraint", _t("project_number"), _t("title")),
        IdKind.COMMITMENT: _f("commitment", _t("title")),
        IdKind.KNOWLEDGE_ASSERTION: _f("knowledge", _t("statement", 80)),
        IdKind.REPORT: _f("report", _t("title"), _d("report_date")),
        IdKind.INTELLIGENCE_ARTIFACT: _f("report", _t("title"), _d("cycle_date")),
        IdKind.MEETING_SERIES: _f("mtg_series", _t("title")),
        IdKind.MEETING_PREP_VERSION: _f("prep", _t("title"), _d("start_at"), _h("start_at")),
        IdKind.SCHEDULE_ACTIVITY: _f(
            "sch_act", _t("project_number"), _t("activity_code"), _t("activity_name")
        ),
        IdKind.SCHEDULE_PUBLICATION: _f("sch_pub", _t("project_number"), _d("data_date")),
        IdKind.CONSTRAINT_SIGNAL: _f("sig_constraint", _t("title"), _d("signal_date")),
        IdKind.STANDUP_SIGNAL: _f("sig_standup", _d("standup_date"), _t("item_label")),
        IdKind.CAPTURE: _f("capture", _t("title", 60), _d("captured_on")),
        IdKind.CONVERSATION: _f("conversation", _t("title"), _d("date")),
        IdKind.TIMELINE_ITEM: _f("timeline", _t("title"), _d("date")),
        IdKind.NOTEBOOK_READ: _f("notebook", _t("notebook_name"), _d("meeting_date")),
        IdKind.PERSON: _f("entity", _t("display_name"), _t("entity_type")),
        IdKind.ORGANIZATION: _f("entity", _t("display_name"), _t("entity_type")),
        # Labelled defaults `{kind}_{title}`, approved by the operator 2026-12-11
        # (WP-CITE corrective cycle 1).
        IdKind.MANAGED_DOCUMENT: _f("document", _t("title")),
        IdKind.SITUATION: _f("situation", _t("title")),
        IdKind.RELATIONSHIP_MEMORY: _f("memory", _t("title", 80)),
        IdKind.STANDUP_LIST_SNAPSHOT: _f("standup_list", _t("title"), _d("as_of")),
    }
)

#: Every kind never cited to the user: receipts, versions, histories, runs,
#: bindings, mutation events and other machinery a user does not cite.
INTERNAL_ONLY: Final = frozenset(IdKind) - frozenset(CITATION_FORMATS)


def _text_value(value: object) -> str:
    if value is None:
        return MISSING
    text = str(value).strip()
    return text or MISSING


def _rendered(spec: FieldSpec, value: object) -> tuple[str, bool]:
    """The escaped field and whether the length rule may cut it."""
    if spec.kind is FieldKind.TEXT:
        text = _text_value(value)
        if spec.max_chars is not None and len(text) > spec.max_chars:
            text = text[: spec.max_chars]
        return escape_field(text), True
    if not isinstance(value, (datetime, date)):
        return MISSING, False
    if spec.kind is FieldKind.DATE:
        return eastern_date(value), False
    if not isinstance(value, datetime):
        return MISSING, False
    return eastern_time(value), False


def _cut(escaped: str, keep: int) -> str:
    """`escaped` cut to at most `keep` characters plus `ELLIPSIS`, never inside an escape."""
    if keep <= 0:
        return ELLIPSIS
    cut = escaped[:keep]
    # Do not leave a lone escaping backslash: count the trailing backslashes.
    trailing = len(cut) - len(cut.rstrip("\\"))
    if trailing % 2 == 1:
        cut = cut[:-1]
    return f"{cut}{ELLIPSIS}"


def _fit(label: str, parts: list[tuple[str, bool]]) -> str:
    """Join the fields; over the limit, cut the longest text field, then the next.

    The longest text field (the earliest on a tie) is cut down to the length of
    the next longest, or less if that alone fits, so long fields are shortened
    evenly rather than one of them to nothing. Date and time fields stay whole.
    """

    def joined() -> str:
        return "_".join([label, *(text for text, _ in parts)])

    while len(joined()) > MAX_HUMAN_CHARS:
        excess = len(joined()) - MAX_HUMAN_CHARS
        lengths = sorted(
            ((len(text), -index) for index, (text, cuttable) in enumerate(parts) if cuttable),
            reverse=True,
        )
        if not lengths or lengths[0][0] <= len(ELLIPSIS):
            break
        length, index = lengths[0][0], -lengths[0][1]
        runner_up = lengths[1][0] if len(lengths) > 1 else 0
        target = max(length - excess, runner_up, len(ELLIPSIS))
        if target >= length:
            target = length - 1
        text = parts[index][0]
        shortened = _cut(text.removesuffix(ELLIPSIS), target - len(ELLIPSIS))
        if len(shortened) >= length:
            break
        parts[index] = (shortened, True)
    return joined()


def human_readable(kind: IdKind, values: Mapping[str, object]) -> str:
    """The human-readable part of `kind`'s citation from its resolved `values`.

    Raises `KeyError` for a kind with no format (`INTERNAL_ONLY`).
    """
    citation_format = CITATION_FORMATS[kind]
    parts = [_rendered(spec, values.get(spec.key)) for spec in citation_format.fields]
    return _fit(citation_format.label, parts)


def cite(record_id: str, human: str) -> str:
    """``[{record_id} | {human}]``; `human` is already rendered and escaped."""
    return f"[{record_id} | {human}]"


def citation(kind: IdKind, record_id: str, values: Mapping[str, object]) -> str:
    """The full citation of one record: `cite` over `human_readable`."""
    return cite(record_id, human_readable(kind, values))


def file_citation(url: str) -> str:
    """``[file: {url}]`` for a safe canonical URL (the caller guarantees it is one)."""
    return f"[file: {escape_field(url)}]"


# ---- the bare-id detector ---------------------------------------------------------

#: The suffix shape every issued id has: lowercase hex, 24 to 64 characters
#: (`issue_identifier` issues 32; derived ids are 24, 32 or 64). Shorter or
#: non-hex suffixes are not matched, so ordinary words such as ``per_week`` or
#: ``op_codes`` are never mistaken for an id.
_SUFFIX: Final = r"[0-9a-f]{24,64}"


def _alternation(kinds: Iterable[IdKind]) -> str:
    ordered = sorted(kinds, key=lambda k: (-len(k.value), k.value))
    return "|".join(re.escape(kind.value) for kind in ordered)


_ID: Final = rf"(?:{_alternation(IdKind)})_{_SUFFIX}"
_CITABLE_ID: Final = rf"(?:{_alternation(CITATION_FORMATS)})_{_SUFFIX}"

#: One bare my-pa record id: a *citable* kind's prefix (an `INTERNAL_ONLY` kind
#: has no citation to ask for, so it is never flagged), ``_`` and a hex suffix,
#: not part of a longer word. A preceding ``\`` does not hide it (markdown's
#: ``\_`` escape is still an id to the reader). `find_bare_ids` excludes the
#: ones that open a well-formed citation and those inside a URL.
BARE_ID: Final = re.compile(rf"(?<![A-Za-z0-9_]){_CITABLE_ID}(?![A-Za-z0-9_])")

#: The opening of a well-formed citation, ``[`` id `` | ``, followed by an
#: escaped human part and ``]``. Only the opening is exempt from the scan: an
#: id written inside the human part (``[cmsg_… | see tsk_…]``) is still bare.
_CITATION: Final = re.compile(rf"(\[{_ID} \| )(?:\\.|[^\\\]\n])+\]")

#: A URL: an id in a link target (``https://host/meetings/mtg_…``) addresses a
#: page rather than citing a record, so it is not flagged.
_URL: Final = re.compile(r"\b[A-Za-z][A-Za-z0-9+.\-]*://[^\s<>()\[\]\"']+")


def _blank(match: re.Match[str], group: int = 0) -> str:
    return " " * len(match.group(group))


def find_bare_ids(text: str) -> tuple[str, ...]:
    """Every distinct bare record id in `text`, in first-seen order.

    The id that opens a well-formed citation (``[id | human]``) is not bare,
    nor is an id inside a URL. An id inside a citation's human-readable part
    is bare (corrective cycle 1, L3).
    """
    masked = _URL.sub(_blank, text)
    masked = _CITATION.sub(
        lambda match: _blank(match, 1) + match.group(0)[len(match.group(1)) :], masked
    )
    return tuple(dict.fromkeys(match.group(0) for match in BARE_ID.finditer(masked)))


def has_bare_ids(texts: Sequence[str]) -> bool:
    """Whether any of `texts` holds a bare record id."""
    return any(find_bare_ids(text) for text in texts)

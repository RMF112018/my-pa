"""How My PA names a record to a person: one table for everything it writes or answers.

The owner, 2026-12-31: citations are readable, show no id "or alike", and are formed the same in all
content that is made by or with My PA's records. This replaces the forms of 2026-12-10 and
2026-12-11 (``email_{subject}_{sender}_...``).

**Two forms.**

* The *visible text* (`human_readable`) is what a person reads, for example
  ``Email from Alice Smith at 9:14 AM on 12/30/2026 with subject Crane schedule``.
* The *tag* (`citation_tag`), ``[{id} | {visible text}]``, is only for text that is handed in to
  My PA and kept there, so that the record can be found again. Whatever is drawn, printed or
  shown leaves the id out.

**The table** is `CITATION_FORMATS`: a sentence with fields for each `IdKind`, and in the fields
the words that stand where nothing is known. Nothing is made up: a sender whose
name nobody knows is shown by the address, a time that is not known is said to be unknown, and a
message whose stored time is the one it was sent says so. `INTERNAL_ONLY` names every kind that is
never cited; a test keeps the two a partition of `IdKind`.

**Fields.** A date is ``mm/dd/yyyy`` and a time ``h:mm AM``, both in ``America/New_York``. A line
break, tab or other control character is one space. In a tag a backslash, a bar and a bracket have a
backslash before them (`escape_field`); the visible text has no escapes.

**Tags from before.** `renewed` reads the words of the replaced form where they can be told apart
without doubt, and says them in the new one.

**Length.** Over `MAX_HUMAN_CHARS` characters the longest text field is shortened (to the next
longest, so long fields shrink evenly) and ends in ``…``; dates, times and the words of the
sentence are never cut.

`find_bare_ids` finds every id in a text that is not in a tag, and `find_old_tags` every tag whose
words are still of the replaced form. Pure and dependency-free.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Final
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo

from my_pa.domain.common.identifiers import IdKind

__all__ = [
    "BARE_ID",
    "CHANGES_IT",
    "CITATION_FORMATS",
    "ELLIPSIS",
    "FILE_TAG",
    "INTERNAL_ONLY",
    "MAX_HUMAN_CHARS",
    "MISSING",
    "OF_THE_ONE_BEFORE",
    "OPEN_ITEMS_CITATION",
    "TIME_ZONE",
    "CitationEnforcement",
    "CitationFormat",
    "FieldKind",
    "FieldSpec",
    "citation_tag",
    "cite",
    "eastern_date",
    "eastern_time",
    "escape_field",
    "file_citation",
    "file_name_citation",
    "find_bare_ids",
    "find_old_tags",
    "has_bare_ids",
    "human_readable",
    "ids_without_words",
    "invitation_citation",
    "misworded_email",
    "name_in_address",
    "not_available",
    "old_words",
    "place_words",
    "renewed",
    "shown_file_tags",
    "shown_text",
    "shown_words",
    "tag_ids",
    "tags_in",
    "unescape_field",
    "with_current_words",
    "with_place",
    "without_plain_citations",
]

#: Every date and time in a citation is shown in this zone.
TIME_ZONE: Final = ZoneInfo("America/New_York")
#: The longest human-readable part, in characters, before the length rule cuts it.
MAX_HUMAN_CHARS: Final = 240
#: The longest tag; a refusal lists tags, and its contract has this limit (`BareRecordId`).
MAX_TAG_CHARS: Final = 512
#: What a cut field ends with.
ELLIPSIS: Final = "…"
#: What a field with no value shows.
MISSING: Final = "unknown"

_ESCAPES: Final = {"\\": "\\\\", "|": "\\|", "[": "\\[", "]": "\\]"}


def _control(character: str) -> bool:
    return ord(character) < 0x20 or 0x7F <= ord(character) < 0xA0


def escape_field(value: str) -> str:
    """`value` with ``\\ | [ ]`` escaped and every control character (newline, tab) a space."""
    out: list[str] = []
    for character in value:
        if _control(character):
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
    """``mm/dd/yyyy`` of `moment` in America/New_York (a `date` is shown as it is)."""
    return f"{_eastern(moment):%m/%d/%Y}"


def eastern_time(moment: datetime) -> str:
    """``h:mm AM`` of `moment` in America/New_York."""
    shown = _eastern(moment)
    if not isinstance(shown, datetime):
        raise ValueError("a citation time needs a datetime")
    return f"{shown.hour % 12 or 12}:{shown:%M %p}"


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

    #: Free text: on one line, the only kind the length rule may cut.
    TEXT = "text"
    #: ``12/30/2026``.
    DATE = "date"
    #: ``at 9:14 AM on 12/30/2026``; a value that is only a day is ``on 12/30/2026``.
    MOMENT = "moment"


@dataclass(frozen=True, slots=True)
class FieldSpec:
    """One field: how its value renders, with the words around it."""

    kind: FieldKind = FieldKind.TEXT
    #: Around a value, with one ``{}``.
    around: str = "{}"
    #: What stands there instead, words and all, when there is no value.
    missing: str = MISSING
    #: A TEXT field's own cap (e.g. a knowledge statement's first 80 characters).
    max_chars: int | None = None


@dataclass(frozen=True, slots=True)
class CitationFormat:
    """The sentence of one record kind; each ``{key}`` is a field of the resolved values."""

    sentence: str
    fields: Mapping[str, FieldSpec]


def _t(around: str = "{}", missing: str = MISSING, max_chars: int | None = None) -> FieldSpec:
    return FieldSpec(FieldKind.TEXT, around, missing, max_chars)


def _d(around: str = "of {}", missing: str = "without a date") -> FieldSpec:
    return FieldSpec(FieldKind.DATE, around, missing)


def _at(around: str = "{}", missing: str = "at an unknown time") -> FieldSpec:
    return FieldSpec(FieldKind.MOMENT, around, missing)


def _f(sentence: str, **fields: FieldSpec) -> CitationFormat:
    return CitationFormat(sentence, MappingProxyType(fields))


_TITLE: Final = _t(missing="without a title")
#: "for project 1234"; nothing at all when the project has no number on record.
_FOR_PROJECT: Final = _t(" for project {}", "")
_PROJECT: Final = _t(", project {}", "")


_NO_SUBJECT: Final = _t("with subject {}", "without a subject")
_SENDER: Final = _t(missing="an unnamed sender")
#: A message of which only the time it was sent, or only some date, is known.
_OTHER_EMAILS: Final[Mapping[str, CitationFormat]] = MappingProxyType(
    {
        "sent_at": _f(
            "Email from {sender} {sent_at} {subject}",
            sender=_SENDER, sent_at=_at("sent {}"), subject=_NO_SUBJECT,
        ),
        "dated": _f(
            "Email from {sender} {dated} {subject}",
            sender=_SENDER, dated=_d("dated {}"), subject=_NO_SUBJECT,
        ),
    }
)  # fmt: skip


def _of_meeting(what: str) -> CitationFormat:
    return _f(f"{what} the meeting {{title}} {{start_at}}", title=_TITLE, start_at=_at())


#: Every citable kind and its sentence. The value keys are what the resolver supplies
#: (`application.citations`); a key it does not supply renders the field's `missing`.
CITATION_FORMATS: Final[Mapping[IdKind, CitationFormat]] = MappingProxyType(
    {
        IdKind.COMMUNICATION_MESSAGE: _f(
            "Email from {sender} {received_at} {subject}",
            sender=_SENDER,
            received_at=_at(),
            subject=_NO_SUBJECT,
        ),
        IdKind.MEETING: _of_meeting("Notes from"),
        IdKind.MEETING_TRANSCRIPT: _of_meeting("Transcript of"),
        IdKind.MEETING_PREP_VERSION: _of_meeting("Prep for"),
        IdKind.NOTEBOOK_READ: _f(
            "Handwritten notes in the notebook {notebook_name} {meeting_date}",
            notebook_name=_t(missing="without a name"),
            meeting_date=_d(),
        ),
        IdKind.MEETING_SERIES: _f("Meeting series {title}", title=_TITLE),
        IdKind.REPORT: _f(
            "Report {title} {report_date}{project_number}",
            title=_TITLE, report_date=_d(), project_number=_FOR_PROJECT,
        ),
        IdKind.INTELLIGENCE_ARTIFACT: _f(
            "Report {title} {cycle_date}{project_number}",
            title=_TITLE, cycle_date=_d(), project_number=_FOR_PROJECT,
        ),
        IdKind.INGEST_SNAPSHOT: _f(
            "Report {report_name} {published_on}{project_number}",
            report_name=_t(missing="without a name"), published_on=_d(),
            project_number=_FOR_PROJECT,
        ),
        IdKind.SCHEDULE_ACTIVITY: _f(
            "Schedule activity {activity_code} {activity_name}{project_number}",
            activity_code=_t(missing="without a code"),
            activity_name=_t(missing="without a name"),
            project_number=_PROJECT,
        ),
        IdKind.SCHEDULE_PUBLICATION: _f(
            "Schedule {data_date}{project_number}",
            data_date=_d("with data date {}", "without a data date"), project_number=_PROJECT,
        ),
        IdKind.TASK: _f("Task {title}", title=_TITLE),
        IdKind.COMMITMENT: _f("Commitment {title}", title=_TITLE),
        IdKind.PROJECT_CONSTRAINT: _f("Constraint {title}", title=_TITLE),
        IdKind.CONSTRAINT_SIGNAL: _f(
            "Signal {signal_date} on the constraint {title}", signal_date=_d(), title=_TITLE
        ),
        IdKind.STANDUP_SIGNAL: _f(
            "Standup signal {standup_date} on {item_label}",
            standup_date=_d(), item_label=_t(missing="an unnamed item"),
        ),
        IdKind.STANDUP_LIST_SNAPSHOT: _f(
            "Standup list {title} {as_of}", title=_TITLE, as_of=_d()
        ),
        IdKind.PROJECT: _f(
            "Project {project_number}{name}",
            project_number=_t("{} ", ""), name=_t(missing="without a name"),
        ),
        IdKind.ENTITY: _f("{entity_type} {display_name}", entity_type=_t(missing="Contact"),
                          display_name=_t(missing="without a name")),
        IdKind.PERSON: _f("Person {display_name}", display_name=_t(missing="without a name")),
        IdKind.ORGANIZATION: _f(
            "Organization {display_name}", display_name=_t(missing="without a name")
        ),
        IdKind.KNOWLEDGE_ASSERTION: _f(
            "Recorded fact {statement}", statement=_t(missing="without words", max_chars=80)
        ),
        IdKind.CAPTURE: _f(
            "Captured note {title} {captured_on}",
            title=_t(missing="without a title", max_chars=60), captured_on=_d(),
        ),
        IdKind.CONVERSATION: _f("Conversation {title} {date}", title=_TITLE, date=_d()),
        IdKind.TIMELINE_ITEM: _f("Timeline entry {title} {date}", title=_TITLE, date=_d()),
        IdKind.MANAGED_DOCUMENT: _f("Document {title}", title=_TITLE),
        IdKind.SITUATION: _f("Situation {title}", title=_TITLE),
        IdKind.RELATIONSHIP_MEMORY: _f(
            "Relationship note {title}", title=_t(missing="without a title", max_chars=80)
        ),
    }
)  # fmt: skip

#: Two sources of a prep that are no record with an id of their own: what the calendar says of a
#: Meeting, and the open items of a project as My PA lists them.
_INVITATION: Final = _of_meeting("Invitation to")
OPEN_ITEMS_CITATION: Final = "the project's list of open items"

#: What a record is called when its own values cannot be read any more.
_KIND_WORDS: Final[Mapping[IdKind, str]] = MappingProxyType(
    {
        IdKind.COMMUNICATION_MESSAGE: "Email",
        IdKind.MEETING: "Meeting notes",
        IdKind.MEETING_TRANSCRIPT: "Meeting transcript",
        IdKind.MEETING_PREP_VERSION: "Meeting prep",
        IdKind.NOTEBOOK_READ: "Handwritten notes",
        IdKind.MEETING_SERIES: "Meeting series",
        IdKind.REPORT: "Report",
        IdKind.INTELLIGENCE_ARTIFACT: "Report",
        IdKind.INGEST_SNAPSHOT: "Report",
        IdKind.SCHEDULE_ACTIVITY: "Schedule activity",
        IdKind.SCHEDULE_PUBLICATION: "Schedule",
        IdKind.TASK: "Task",
        IdKind.COMMITMENT: "Commitment",
        IdKind.PROJECT_CONSTRAINT: "Constraint",
        IdKind.CONSTRAINT_SIGNAL: "Signal on a constraint",
        IdKind.STANDUP_SIGNAL: "Standup signal",
        IdKind.STANDUP_LIST_SNAPSHOT: "Standup list",
        IdKind.PROJECT: "Project",
        IdKind.ENTITY: "Contact",
        IdKind.PERSON: "Person",
        IdKind.ORGANIZATION: "Organization",
        IdKind.KNOWLEDGE_ASSERTION: "Recorded fact",
        IdKind.CAPTURE: "Captured note",
        IdKind.CONVERSATION: "Conversation",
        IdKind.TIMELINE_ITEM: "Timeline entry",
        IdKind.MANAGED_DOCUMENT: "Document",
        IdKind.SITUATION: "Situation",
        IdKind.RELATIONSHIP_MEMORY: "Relationship note",
    }
)

#: Every kind never cited to the user: receipts, versions, histories, runs,
#: bindings, mutation events and other machinery a user does not cite.
INTERNAL_ONLY: Final = frozenset(IdKind) - frozenset(CITATION_FORMATS)


#: Signs without a width, and those that turn the direction of the text around.
_INVISIBLE: Final = re.compile("[\u200b\u200e\u200f\u202a-\u202e\u2066-\u2069\ufeff]")


def _one_line(value: object) -> str:
    text = "" if value is None else _INVISIBLE.sub("", str(value))
    return " ".join("".join(" " if _control(one) else one for one in text).split())


def _rendered(spec: FieldSpec, value: object) -> tuple[str, bool]:
    """The field's words, and whether they are a value that the length rule may cut."""
    if spec.kind is FieldKind.TEXT:
        text = _without_ids(_one_line(value))
        if spec.max_chars is not None and len(text) > spec.max_chars:
            text = f"{text[: spec.max_chars].rstrip()}{ELLIPSIS}"
        return text, bool(text)
    if isinstance(value, datetime) and spec.kind is FieldKind.MOMENT:
        return f"at {eastern_time(value)} on {eastern_date(value)}", False
    if isinstance(value, date):
        shown = eastern_date(value)
        return f"on {shown}" if spec.kind is FieldKind.MOMENT else shown, False
    return "", False


def human_readable(kind: IdKind, values: Mapping[str, object]) -> str:
    """The visible text of `kind`'s citation from its resolved `values`. No id, no escapes.

    Raises `KeyError` for a kind with no format (`INTERNAL_ONLY`).
    """
    form = CITATION_FORMATS[kind]
    if kind is IdKind.COMMUNICATION_MESSAGE and "received_at" not in values:
        form = next((other for key, other in _OTHER_EMAILS.items() if key in values), form)
    return _sentence(form, values)


def invitation_citation(values: Mapping[str, object]) -> str:
    """``Invitation to the meeting OAC at 9:30 AM on 12/30/2026``, from a Meeting's values."""
    return _sentence(_INVITATION, values)


def _sentence(form: CitationFormat, values: Mapping[str, object]) -> str:
    parts = {key: _rendered(spec, values.get(key)) for key, spec in form.fields.items()}

    def joined() -> str:
        words = {
            key: spec.around.format(parts[key][0]) if parts[key][0] else spec.missing
            for key, spec in form.fields.items()
        }
        return form.sentence.format(**words)

    # The longest text (the earliest on a tie) is cut down to the length of the next longest, or
    # less if that alone fits, so that long texts are shortened evenly.
    while (excess := len(joined()) - MAX_HUMAN_CHARS) > 0:
        texts = sorted(((len(text), key) for key, (text, cut) in parts.items() if cut),
                       key=lambda one: -one[0])  # fmt: skip
        if not texts or texts[0][0] <= len(ELLIPSIS) + 1:
            break
        length, key = texts[0]
        floor = texts[1][0] if len(texts) > 1 else 0
        target = min(max(length - excess, floor, len(ELLIPSIS) + 1), length - 1)
        text = parts[key][0].removesuffix(ELLIPSIS)
        parts[key] = (f"{text[: target - len(ELLIPSIS)].rstrip()}{ELLIPSIS}", True)
    return joined()


def not_available(kind: IdKind) -> str:
    """What is shown for a record whose values cannot be read, or not by this reader."""
    return f"{_KIND_WORDS.get(kind, 'Record')} (record not available)"


def cite(record_id: str, human: str) -> str:
    """The tag ``[{record_id} | {human}]``, for text that is handed in; `human` is visible text.

    Escapes can double its length: it is cut so that the tag has at most `MAX_TAG_CHARS`."""
    said, room = escape_field(human), MAX_TAG_CHARS - len(record_id) - len("[ | ]")
    kept = human
    while len(said) > room and kept:
        kept = kept[: len(kept) - max(1, (len(said) - room) // 2)].rstrip()
        said = f"{escape_field(kept)}{ELLIPSIS}"
    return f"[{record_id} | {said}]"


def citation_tag(kind: IdKind, record_id: str, values: Mapping[str, object]) -> str:
    """The tag of one record: `cite` over `human_readable`."""
    return cite(record_id, human_readable(kind, values))


def file_name_citation(name: str | None, place: str | None = None) -> str:
    """``File Gate log.pdf, page 4``."""
    said = f"File {_one_line(name) or 'without a name'}"
    return f"{said}, {_one_line(place)}" if _one_line(place) else said


def file_citation(url: str) -> str:
    """The tag of a file that has only an address: ``[file: {url} | File {name}]``."""
    return f"[file: {escape_field(url)} | {escape_field(file_name_citation(name_in_address(url)))}]"


def with_place(tag: str, place: str) -> str:
    """The tag of a file with a place in it: ``[... | File R.pdf, page 4]``."""
    return f"{tag.removesuffix(']')}, {escape_field(place_words(_one_line(place)))}]"


def name_in_address(address: str) -> str | None:
    """The file name an address or a path ends in, when it has one."""
    name = unquote(urlsplit(address).path).rstrip("/").rsplit("/", 1)[-1]
    return name if "." in name.strip(".") else None


#: `[file: url]`, `[file: url | words]`: a file by its address.
_URL_TAG: Final = re.compile(r"\[file:\s*([^\s|\]]+?)\s*(?:\\?\|\s*((?:\\.|[^\\\]\n])*))?\]")
#: `[drive/path | file_name | place]`, `[drive/path | File name, place]`: a file by its place.
_PATH_TAG: Final = re.compile(
    r"\[(?!file:)((?:\\.|[^\\\[\]|/\n]){1,1000}/(?:\\.|[^\\\[\]|\n]){1,1000}?) \\?\| "
    r"((?:file_|File )(?:\\.|[^\\\]\n])*)\]"
)
#: Either of them, with the blanks before it.
FILE_TAG: Final = re.compile(rf"(?<![ \t])[ \t]*(?:{_URL_TAG.pattern}|{_PATH_TAG.pattern})")
#: ``page:4`` and its like, as extraction names a place in a file.
_PLACE: Final = re.compile(r"^([a-z]+):(?=\S)")


def place_words(locator: str) -> str:
    """``page 4`` for ``page:4``; the places of a file within a file one after another."""
    if re.match(r"[a-z]+:\S", locator) is None:
        return locator
    return ", ".join(_PLACE.sub(r"\1 ", re.sub(r"^([a-z]+):(\d+):", r"\1 \2 ", one))
                     for one in locator.split("#"))  # fmt: skip


#: Words that end as the name of a file does.
_A_FILE_NAME: Final = re.compile(r"\w\.[A-Za-z][A-Za-z0-9]{1,4}$")


#: ``external_reference``: what a file is to its project, as it is stored.
_A_CODE: Final = re.compile(r"[a-z]+(?:_[a-z]+)+")


def _file_words(address: str, words: str) -> str:
    """What a person reads of a file tag: `words` when they are of today's form."""
    if words.startswith("File "):
        return unescape_field(words)
    parts = [unescape_field(one).strip() for one in re.split(r"(?<!\\)\|", words)]
    name = name_in_address(unescape_field(address))
    if parts[0].startswith("file_"):
        name = parts.pop(0).removeprefix("file_")
    elif parts[0] and (name is None or _A_FILE_NAME.search(parts[0])):
        name = parts.pop(0)  # its label names the file better than the address does
    said = (one.replace("_", " ") if _A_CODE.fullmatch(one) else place_words(one) for one in parts)
    return file_name_citation(name, ", ".join(one for one in said if one))


def shown_file_tags(text: str) -> str:
    """`text` with each file tag as its words alone, without address, drive and folders."""

    def words(match: re.Match[str]) -> str:
        return f"[{escape_field(_file_words(match.group(1), match.group(2) or ''))}]"

    return _PATH_TAG.sub(words, _URL_TAG.sub(words, text))


#: The ways to name an email that are not the table's: ``Mail from Bob``, ``The e-mail of Bob``,
#: ``Alice, email, 12/30/2026``, ``Email Alice 12/30/26`` and ``email_Crane_Alice``.
_AN_EMAIL: Final = re.compile(
    r"(?i)(?:source:\s*)?(?:"
    r"e-?mail_"
    r"|(?:an?\s+|the\s+)?(?:(?:outlook|gmail)\s+)?(?:e-?mails?|mails?|(?<=k\s)messages?)"
    r"(?:\s*$|:\s*from\b|,|\s+(?:from|of|by|to|with|sent|received|dated|on|at)\b"
    r"|\s[^:]*\d{1,2}/\d{1,2})"
    r"|.*?,\s*(?:an?\s+)?e-?mail\s*(?:$|[,(]|(?:from|of|by|sent|received|dated|on|at)\b|\d)"
    r")"
)
#: The name of a file, with or without a place in it: ``Email log.pdf, page 3``.
_NAMED_FILE: Final = re.compile(
    r"(?:Source: )?(?!e-?mails?\s+(?:from|of)\b)[^,]*\w\.[A-Za-z][A-Za-z0-9]{1,4}(?:,.*)?$",
    re.IGNORECASE,
)
_EMAIL_FORM: Final = re.compile(
    r"(?:Source: )?Email from \S.*? (?:(?:sent )?at (?:1[0-2]|[1-9]):[0-5]\d [AP]M"
    r" on \d\d/\d\d/\d{4}"
    r"|dated \d\d/\d\d/\d{4}|at an unknown time) (?:with subject \S|without a subject)"
)


def misworded_email(source: str) -> bool:
    """Whether `source` names an email in other words than the table's."""
    return (
        _AN_EMAIL.match(source) is not None
        and _EMAIL_FORM.match(source) is None
        and _NAMED_FILE.match(source) is None
    )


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
_CITATION: Final = re.compile(rf"(\[{_ID} \\?\| )(?:\\.|[^\\\]\n])+\]")

#: A URL: an id in a link target (``https://host/meetings/mtg_…``) addresses a
#: page rather than citing a record, so it is not flagged.
_URL: Final = re.compile(r"\b[A-Za-z][A-Za-z0-9+.\-]*://[^\s<>()\[\]\"']+")


#: The words of the replaced form: ``email_{subject}_{sender}_...`` and its like.
_OLD_WORDS: Final = re.compile(
    r"(?:email|notes|transcript|task|pul|entity|project|constraint|commitment|knowledge|report"
    r"|mtg_series|prep|sch_act|sch_pub|sig_constraint|sig_standup|capture|conversation|timeline"
    r"|notebook|document|situation|memory|standup_list|file)_"
)
#: ``[id | words]`` and what is written like it: with the bar escaped (in a table), with several
#: ids, with another sign before the words, or without words.
_TAG: Final = re.compile(
    rf"\[\s*({_ID}(?:\s*[,;]\s*{_ID})*)(?![A-Za-z0-9_])"
    r"\s*(?:\\?\||[,;:\u2013\u2014-])?\s*((?:\\.|[^\\\]\n]){0,2000})\]"
)
_ANY_ID: Final = re.compile(rf"(?<![A-Za-z0-9_]){_ID}(?![A-Za-z0-9_])")
#: What is left of a link whose words are a tag themselves.
_TO_AN_ADDRESS: Final = re.compile(r"\]\([^)\n]{1,2000}\)")
_LINK: Final = re.compile(r"\[((?:\\.|[^\[\]\\\n]){1,2000})\]\([^)\n]{1,2000}\)")


def _without_ids(text: str) -> str:
    """A name or a subject without any record id in it."""
    if _ANY_ID.search(text) is None:
        return text
    said = _TAG.sub(lambda match: unescape_field(match[2]), text)
    return " ".join(_ANY_ID.sub("", _URL.sub(_no_id_in_address, said)).split())


def _no_id_in_address(match: re.Match[str]) -> str:
    return "" if _ANY_ID.search(match[0]) else match[0]


def tag_ids(ids: str) -> tuple[str, ...]:
    """The ids of one tag, in their order."""
    return tuple(_ANY_ID.findall(ids))


def old_words(human: str) -> bool:
    """Whether these are the words of a tag from before 2026-12-31."""
    return _OLD_WORDS.match(human) is not None


#: The replaced forms: the word before the fields, and the fields in their order. A name with a
#: "?" may be left out at the end.
_OLD_FORMS: Final[Mapping[IdKind, tuple[str, tuple[str, ...]]]] = MappingProxyType(
    {
        IdKind.COMMUNICATION_MESSAGE: ("email", ("subject", "sender", "received_at", "time?")),
        IdKind.MEETING: ("notes", ("title", "start_at", "time?")),
        IdKind.MEETING_TRANSCRIPT: ("transcript", ("title", "start_at", "time?")),
        IdKind.MEETING_PREP_VERSION: ("prep", ("title", "start_at", "time?")),
        IdKind.TASK: ("task", ("title",)),
        IdKind.INGEST_SNAPSHOT: ("pul", ("project_number", "report_name", "published_on")),
        IdKind.PROJECT: ("project", ("project_number", "name")),
        IdKind.PROJECT_CONSTRAINT: ("constraint", ("", "title")),
        IdKind.COMMITMENT: ("commitment", ("title",)),
        IdKind.REPORT: ("report", ("title", "report_date")),
        IdKind.INTELLIGENCE_ARTIFACT: ("report", ("title", "cycle_date")),
        IdKind.MEETING_SERIES: ("mtg_series", ("title",)),
        IdKind.SCHEDULE_ACTIVITY: (
            "sch_act", ("project_number", "activity_code", "activity_name"),
        ),
        IdKind.SCHEDULE_PUBLICATION: ("sch_pub", ("project_number", "data_date")),
        IdKind.CONSTRAINT_SIGNAL: ("sig_constraint", ("title", "signal_date")),
        IdKind.STANDUP_SIGNAL: ("sig_standup", ("standup_date", "item_label")),
        IdKind.CAPTURE: ("capture", ("title", "captured_on")),
        IdKind.NOTEBOOK_READ: ("notebook", ("notebook_name", "meeting_date")),
        IdKind.MANAGED_DOCUMENT: ("document", ("title",)),
        IdKind.SITUATION: ("situation", ("title",)),
        IdKind.RELATIONSHIP_MEMORY: ("memory", ("title",)),
        IdKind.STANDUP_LIST_SNAPSHOT: ("standup_list", ("title", "as_of")),
        IdKind.ENTITY: ("entity", ("display_name", "entity_type")),
        IdKind.PERSON: ("entity", ("display_name", "")),
        IdKind.ORGANIZATION: ("entity", ("display_name", "")),
    }
)  # fmt: skip
_OLD_DAY: Final = re.compile(r"(\d\d)/(\d\d)/(\d\d)")
_OLD_TIME: Final = re.compile(r"(\d\d):(\d\d)")


def unescape_field(value: str) -> str:
    """The text of which `escape_field` made `value`."""
    return re.sub(r"\\([\\|\[\]])", r"\1", value)


def renewed(kind: IdKind, human: str) -> str | None:
    """The words of an old tag in the new form, or `None` when they can be read in two ways.

    `human` has no escapes. A field may itself have had a "_": only as many parts as the form has
    fields leave no doubt, and each date has to be one.
    """
    label, fields = _OLD_FORMS.get(kind, ("", ()))
    if not fields or not human.startswith(f"{label}_"):
        return None
    rest = human[len(label) + 1 :]
    parts = [rest] if len(fields) == 1 else rest.split("_")  # one field: nothing to doubt
    wanted = fields if len(parts) == len(fields) else tuple(f for f in fields if f[-1:] != "?")
    if len(parts) != len(wanted):
        return None
    values: dict[str, object] = {}
    days = [spec.kind is not FieldKind.TEXT for spec in _specs(kind, wanted)]
    for name, part, is_day in zip(wanted, parts, days, strict=True):
        said = part.strip()
        if name == "time?":
            values |= _with_time(values, wanted[wanted.index(name) - 1], said)
        elif not said or said == MISSING or not name:
            continue
        elif not is_day:
            values[name] = said.capitalize() if name == "entity_type" else said
        elif (day := _old_day(said)) is None:
            return None
        else:
            values[name] = day
    return human_readable(kind, values)


def _specs(kind: IdKind, names: Sequence[str]) -> list[FieldSpec]:
    known = CITATION_FORMATS[kind].fields
    return [known.get(name, FieldSpec()) for name in names]


def _old_day(said: str) -> date | None:
    match = _OLD_DAY.fullmatch(said)
    try:
        return None if match is None else date(2000 + int(match[3]), int(match[1]), int(match[2]))
    except ValueError:
        return None


def _with_time(values: Mapping[str, object], name: str, said: str) -> dict[str, object]:
    day, match = values.get(name), _OLD_TIME.fullmatch(said)
    if not isinstance(day, date) or match is None or int(match[1]) > 23 or int(match[2]) > 59:
        return {}
    return {
        name: datetime(day.year, day.month, day.day, int(match[1]), int(match[2]), tzinfo=TIME_ZONE)
    }


def shown_words(record_id: str, human: str) -> str:
    """What a person reads for the tag of this record, whose words are `human` (no escapes)."""
    if not old_words(human):
        return human
    kind = _kind_of(record_id)
    if kind is None:
        return "Record (record not available)"
    if (said := renewed(kind, human)) is not None:
        return said
    # They can be read in two ways: its own words, without the signs of a code.
    label = (_OLD_WORDS.match(human) or _OLD_WORDS.match("file_"))[0]  # type: ignore[index]
    kept = " ".join(_without_ids(human.removeprefix(label)).replace("_", " ").split())
    return f"{_KIND_WORDS.get(kind, 'Record')} {kept}" if kept else not_available(kind)


def _kind_of(record_id: str) -> IdKind | None:
    prefix = record_id.rpartition("_")[0]
    return next((kind for kind in IdKind if kind.value == prefix), None)


def with_current_words(text: str, words: Mapping[str, str | None]) -> str:
    """`text` with each old tag's words replaced by those of `words`, where there are some.

    A tag of several records gets the words of all of them, or keeps its own."""

    def renew(match: re.Match[str]) -> str:
        now = [words.get(one) for one in tag_ids(match[1])]
        if not old_words(unescape_field(match[2])) or not all(now):
            return match[0]
        said = "; ".join(dict.fromkeys(one for one in now if one))
        return f"[{match[1]} | {escape_field(said)}]"

    return _TAG.sub(renew, text)


def shown_text(text: str, words: Mapping[str, str | None] = MappingProxyType({})) -> str:
    """`text` as a person reads it: each tag is its words alone, and no id is left in it.

    An id without words gets those of `words`, else says what kind of record it is."""

    def named(record_id: str) -> str:
        kind = _kind_of(record_id)
        return words.get(record_id) or (not_available(kind) if kind else "Record")

    def tag(match: re.Match[str]) -> str:
        ids = tag_ids(match[1])
        said = _without_ids(unescape_field(match[2])).strip()
        if said:
            return f"[{escape_field(shown_words(ids[0], said))}]"
        return f"[{escape_field('; '.join(dict.fromkeys(named(one) for one in ids)))}]"

    said = shown_file_tags(_TAG.sub(tag, text))
    if _ANY_ID.search(said) is None:
        return said
    said = _LINK.sub(lambda match: match[1] if _ANY_ID.search(match[0]) else match[0], said)
    said = _TO_AN_ADDRESS.sub(lambda match: "]" if _ANY_ID.search(match[0]) else match[0], said)
    said = _URL.sub(
        lambda match: "(a page of My PA)" if _ANY_ID.search(match[0]) else match[0], said
    )
    return _ANY_ID.sub(lambda match: escape_field(named(match[0])), said)


def tags_in(text: str) -> tuple[tuple[str, str], ...]:
    """Every tag of records in `text`: its ids, and its words as they are written there."""
    return tuple(match.groups() for match in _TAG.finditer(text))  # type: ignore[misc]


def find_old_tags(text: str) -> tuple[str, ...]:
    """The ids whose tags still have words of the replaced form, each once."""
    return tuple(
        dict.fromkeys(
            one
            for ids, human in tags_in(text)
            if old_words(unescape_field(human))
            for one in tag_ids(ids)
        )
    )


def ids_without_words(text: str) -> tuple[str, ...]:
    """The ids that `text` names without saying what they are, each once."""
    left = _TAG.sub(lambda match: match[1] if not match[2].strip() else "", text)
    return tuple(dict.fromkeys(_ANY_ID.findall(_URL.sub("", left))))


_WHEN: Final = r"at \d{1,2}:\d\d [AP]M on \d\d/\d\d/\d{4}"
_BEGINS: Final = (
    r"Email from|(?:Notes from|Transcript of|Prep for|Invitation to) the meeting"
    r"|Handwritten notes in the notebook"
)
#: One sentence of the table that can be told from other text: those with a date in their form.
_PLAIN: Final = re.compile(
    rf"Email from \S.{{0,240}}? (?:(?:sent )?{_WHEN}|dated \d\d/\d\d/\d{{4}}|at an unknown time) "
    r"(?:without a subject|with subject (?P<subject>"
    rf"(?:(?![.;] +[A-Z]|[;,] (?:{_BEGINS})|[\])|]).){{1,240}}))"
    rf"|(?:Notes from|Transcript of|Prep for|Invitation to) the meeting \S.{{0,240}}? "
    rf"(?:{_WHEN}|on \d\d/\d\d/\d{{4}}|at an unknown time)"
    r"|Handwritten notes in the notebook \S.{0,240}? (?:of \d\d/\d\d/\d{4}|without a date)"
)
_A_BEGINNING: Final = re.compile(rf"(?<![^\W_])(?:{_BEGINS})")
_AND_ANOTHER: Final = re.compile(rf"[.;,]\s{{0,9}}(?={_BEGINS})")
#: What stands right before a citation: an open bracket, or the word for a source, both perhaps
#: with the signs of bold or slanted text.
_OPENED: Final = re.compile(r"[ \t]*\\?([(\[])\s?(?:(?:sources?|see|per):?\s)?$", re.IGNORECASE)
_LABEL: Final = re.compile(
    r"[ \t]*(?:[-\u2013\u2014;,]\s?)?(?<!\w)(?<![*_])[*_]{0,3}[Ss]ources?(?:[*_]{1,3}:|:[*_]{0,3})"
    r"\s?[*_]{0,3}$"
)
#: The end of what an item says. Without such a sign the citation can be what the sentence is
#: about ("Answer Email from ..."), and with a colon it is: it stays.
_SAID: Final = re.compile(
    r"(?:[.!?)\]][\"'\u201d\u2019]?[*_]{0,3}|[ \t]*[;,]"
    r"|\s[-\u2013\u2014])\s{0,3}(?<![*_])[*_]{0,3}$"
)
_SEPARATOR: Final = re.compile(r"(?:[ \t]*[-\u2013\u2014;,])?\s{0,3}(?<![*_])[*_]{0,3}$")
_CLOSED: Final = re.compile(r"[.;]?\\?([)\]])")
_THE_END: Final = re.compile(r"[*_]{0,3}[.;,]?[*_]{0,3}\s*$")
_NEXT_SENTENCE: Final = re.compile(r"[.;]\s+[A-Z]")
#: Signs at the end of a line that may belong to text before the citation.
_SIGNS_LAST: Final = re.compile(r"([*_])\1{0,2}(?=\s*$)")
_ANSWER_SIGNS: Final = re.compile(r"(?:(?:re|fwd?|aw|wg):\s*)*", re.IGNORECASE)
#: A subject has no sign at its end: behind one of these the text of the item may have begun.
_MAY_BE_TEXT: Final = re.compile(r"[:;,]|\s[-\u2013\u2014]\s")
#: Before the text of an item: its mark, or that of a quote.
_ITEM_MARK: Final = re.compile(r"[\s>]*(?:[-*+\u2022]|\d+[.)])?\s*")


def without_plain_citations(text: str) -> str:
    """`text` without the citations that stand in it as plain sentences (page 1).

    An assistant that still writes `citation` in a prep leaves no id by which to know it. One goes
    only where it can be told from the text: in brackets, after "Source:", or at the end of an
    item, behind the sign that ends what it says. A heading, and the name of one, is never
    touched. In doubt it stays: a line too much is better than a fact lost."""
    return "\n".join(_without_plain(_without_lists(line)) for line in text.split("\n"))


#: A word that takes something back. What has one is no mere source: it stays.
_TAKES_BACK: Final = re.compile(
    r"\b(?:(?:not|never)(?: \w+){0,2} (?:confirmed|verified|approved|checked)|unconfirmed"
    r"|unverified|superseded|withdr[ae]wn?|revoked|disputed|retracted)\b",
    re.IGNORECASE,
)
#: Words that can change what a statement says. A wide list on purpose: who finds one shows less
#: or keeps more, and so says nothing false.
CHANGES_IT: Final = re.compile(
    r"\b(?:not?|never|none|nobody|nothing|neither|nor|without|cannot|\w+n['\u2019]t|unless|until|till"
    r"|only|if|except|but|however|though|although|provided|subject to|on condition"
    r"|withdr[ae]w\w*|supersed\w*|cancel\w*|reject\w*|refus\w*|declin\w*|den(?:y|ied|ies)|revok\w*"
    r"|disput\w*|retract\w*|void\w*|dropped|exclud\w*|replaced|obsolete|outdated|wrong|incorrect|false"
    r"|\w*confirm\w*|\w*verif\w*|\w*approv\w*|tb[cd]|pending|await\w*|open|unclear|unknown|assum\w*"
    r"|doubt\w*|alleg\w*|claim\w*|rumou?rs?|may|might|could|would|should|perhaps|maybe|possibl[ey]"
    r"|probabl[ey]|postponed|delayed|on hold|stopped|suspended|expired"
    r"|likely|estimated?|proposed|draft)\b|\?",
    re.IGNORECASE,
)
#: What begins so says something of what stands before it.
OF_THE_ONE_BEFORE: Final = re.compile(
    rf"[\W_]*(?:{_TAKES_BACK.pattern}|(?:not|never|only if|unless|except)\b)", re.IGNORECASE
)
#: The same in a source: there only as a condition, or behind a comma, for the subject of an email
#: has such words of its own.
_BUT: Final = re.compile(
    r"\b(?:but|unless|only (?:if|when|after|once)|provided that|on condition)\b"
    rf"|[;,]\s[^;,]{{0,200}}?(?:{CHANGES_IT.pattern})",
    re.IGNORECASE,
)
#: Where in a file: of `place_words`, and as people write it.
_A_PLACE: Final = (
    r", (?:pages?|sheets?|lines?|rows?|slides?|parts?|files?) "
    r"[A-Z]{0,4}-?\d[\w.-]{0,12}(?:(?: to |-|\u2013)[A-Z]{0,4}-?\d[\w.-]{0,12})?"
)
_EXTENSION: Final = (
    r"pdf|docx?|docm|xlsx?|xlsm|xlsb|csv|pptx?|txt|md|rtf|msg|eml|html?|dwg|dxf|dgn|rvt|ifc|nw[cdf]"
    r"|jpe?g|png|tiff?|gif|heic|bmp|zip|xer|xml|mpp|json|vsdx?|od[pst]"
)
#: One source in brackets, which say where it ends. Everything that is not surely one stays: a
#: source too much is better than a statement lost. "File it at ..." is something to do.
_ONE_SOURCE: Final = re.compile(
    rf"Email from \S.{{0,240}}? (?:(?:sent )?{_WHEN}|dated \d\d/\d\d/\d{{4}}|at an unknown time) "
    r"(?:without a subject|with subject (?:(?![.;] +[A-Z]).){1,240})"
    r"|(?:Notes from|Transcript of|Prep for|Invitation to) the meeting \S.{0,240}? "
    rf"(?:{_WHEN}|on \d\d/\d\d/\d{{4}}|at an unknown time)"
    r"|Handwritten notes in the notebook \S.{0,240}? (?:of \d\d/\d\d/\d{4}|without a date)"
    r"|File (?!(?:an?|the|this|that|these|those|it|them|all|any|each|every|no|your|our|his|her"
    r"|their|my|one|by|in|at|on|to|with|under|as|for|and|or) )\S(?:(?![.;] +[A-Z]).){0,240}?"
    rf"(?:\.(?i:{_EXTENSION})(?:{_A_PLACE}){{0,4}}|(?:{_A_PLACE}){{1,4}})"
    rf"|{re.escape(OPEN_ITEMS_CITATION)}"
)
_RESTS_ON: Final = re.compile(
    r"Rests on (?P<sources>.+?)\.(?P<more> Not all of this is confirmed\.)?"
)
_A_LABEL: Final = re.compile(r"[*_]{0,3}[Ss]ources?[*_]{0,3}:[*_]{0,3} ?")
#: "Source: ..." at the end of a line.
_LABELLED: Final = re.compile(rf"(?<![^\s(]){_A_LABEL.pattern}(?=\S)")
_MOST_IN_BRACKETS: Final = 2_000


#: "File RFI 12 with the city, part 2" can be something to do.
_TO_DO: Final = re.compile(r"File .*?\s(?:in|with|at|by|for|to(?! [A-Z]{0,4}-?\d))\s")


def _only_sources(text: str, *, named: bool) -> bool:
    """`named`: words before it say that sources follow."""
    if len(text) > _MOST_IN_BRACKETS or _TAKES_BACK.search(text) or _BUT.search(text):
        return False
    return all(
        _ONE_SOURCE.fullmatch(one) and (named or not _TO_DO.match(one)) for one in text.split("; ")
    )


def _without_lists(line: str) -> str:
    """`line` without each pair of brackets that holds nothing but sources, as My PA writes them
    behind a statement of a prep, and without "Source: ..." of the same at its end."""
    if line.lstrip().startswith(("#", "Detail:")) or ("(" not in line and "ource" not in line
                                                      and "[" not in line):  # fmt: skip
        return line
    gone: list[tuple[int, int, str]] = []
    opened: list[int] = []
    for at, sign in enumerate(line):
        if at and line[at - 1] == "\\":
            continue  # a sign of the text itself; `_without_plain` knows those
        if sign in "([":
            opened.append(at)
        elif sign in ")]" and opened:
            begin = opened.pop()
            if f"{line[begin]}{sign}" not in ("()", "[]"):
                continue
            inside = line[begin + 1 : at]
            rests = _RESTS_ON.fullmatch(inside) if inside.startswith("Rests on ") else None
            sources = rests["sources"] if rests else _A_LABEL.sub("", inside, count=1)
            if _only_sources(sources, named=sources != inside):
                more = (rests["more"] or "") if rests else ""
                gone = [one for one in gone if one[0] < begin]  # those within it
                gone.append((begin, at + 1, more))
    left = line
    for begin, end, more in reversed(gone):
        # With the signs of bold or slanted text around the brackets.
        signs = 0
        while (
            signs < 3
            and left[begin - signs - 1 : begin - signs] in ("*", "_")
            and (left[begin - signs - 1] == left[end + signs : end + signs + 1])
        ):
            signs += 1
        before = left[: begin - signs].rstrip()
        left = before + more + left[end + signs :] if before else left[end + signs :].lstrip()
    if not _ITEM_MARK.sub("", left, count=1).strip(" .;,|-\u2013\u2014"):
        left = line  # the line is nothing but its source
    if (label := _LABELLED.search(left)) is not None:
        said = left[label.end() :].rstrip()
        # Without brackets nobody can tell where the subject of an email ends (`_without_plain`).
        if "Email from" not in said and (
            _only_sources(said, named=True) or _only_sources(said.removesuffix("."), named=True)
        ):
            left = left[: label.start()].rstrip()
    return left


def _without_plain(line: str) -> str:
    if line.lstrip().startswith(("#", "Detail:")):
        return line
    kept, at, found = [], 0, _A_BEGINNING.search(line)
    while found is not None:
        begin = end = found.start()
        doubt = more_text = False
        while (one := _PLAIN.match(line, end)) is not None:
            subject = (one["subject"] or "").rstrip(" .;,")
            more_text = more_text or "; " in subject
            doubt = doubt or bool(_MAY_BE_TEXT.search(_ANSWER_SIGNS.sub("", subject, count=1)))
            end = one.end()
            if (more := _AND_ANOTHER.match(line, end)) is None:
                break
            end = more.end()
        taken = line[begin:end]
        # Behind "; " in a subject stands no other source, or the subject had ended there.
        if more_text or _TAKES_BACK.search(taken) or _BUT.search(taken):
            end = begin  # it stays, also in brackets
        if end > begin and (cut := _place(line, at, begin, end, doubt)) is not None:
            kept.append(line[at : cut[0]])
            at = end = cut[1]
        found = _A_BEGINNING.search(line, max(end, begin + 1))
    return "".join([*kept, line[at:]])


def _place(line: str, at: int, begin: int, end: int, doubt: bool) -> tuple[int, int] | None:
    """From where to where the citations at `begin` to `end` go, or `None`: they stay."""
    near = max(at, begin - 40)
    before = line[near:begin]
    opened, closed = _OPENED.search(before), _CLOSED.match(line, end)
    if opened and closed and f"{opened[1]}{closed[1]}" in ("()", "[]"):
        return _with_signs(line, near + opened.start(), closed.end())
    last = _THE_END.match(line, end)
    if doubt:
        return None
    if label := _LABEL.search(before):
        start = near + label.start()
        if last:
            return start, _but_for_signs(line, start, last.end())
        ended = line[:start].endswith((".", ";"))  # one full stop is enough
        return (start, end + ended) if _NEXT_SENTENCE.match(line, end) else None
    said = _ITEM_MARK.sub("", line[:begin], count=1)
    separator = _SEPARATOR.search(before)
    if last is None or not said or separator is None or not _SAID.search(before):
        return None
    start = near + separator.start()
    return start, _but_for_signs(line, start, last.end())


def _with_signs(line: str, start: int, end: int) -> tuple[int, int]:
    """The same place with the signs of slanted or bold text that stood around nothing else."""
    for signs in ("***", "**", "*", "__", "_"):
        if line.startswith(signs, end) and line.endswith(signs, 0, start):
            begin = start - len(signs)
            while begin and line[begin - 1] in " \t":
                begin -= 1
            return begin, end + len(signs)
    return start, end


def _but_for_signs(line: str, start: int, end: int) -> int:
    """`end`, or before the signs there when what opens them is text that stays."""
    signs = _SIGNS_LAST.search(line, start, end)
    if signs is None or line.count(signs[0], start, signs.start()):
        return end
    return signs.start() if line.count(signs[0], 0, start) % 2 else end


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

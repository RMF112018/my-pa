"""What the shared vector index holds, and how a source's text becomes chunks (WP-LMR-1).

Pure and standard-library only. The persistence registry
(`infrastructure.persistence.embedding_chunks`) reads each source's rows; this module
decides, per source kind, what text is indexed, how it is cut into chunks and
whether the source is *derived* (text this system generated itself, which a search
excludes unless asked).

**The vocabulary is closed and wider than the registry.** `SemanticSourceKind` names
every kind the design admits, so the stored CHECK need not change when one of them
is wired up (a kind added later, as WP-SUS-1's `standup_item`, restates it);
`INDEXED_KINDS` is what the sweep reads today. `managed_document` and `file` wait
for a content reader (their bytes live outside the database); each is one policy
entry here plus one reader there. Which kinds a search may reach is
`application.semantic_search.SEARCHABLE_KINDS` (`standup_item` since WP-SUS-2).

**Kinds with their own step** (`OWN_STEP_KINDS`). `project_document_passage`
(WP-PDI-4) is one admitted, current, captured PDI passage. It is indexed by its
own cycles step (`MY_PA_PDI_SEMANTIC_ENABLED`, its own lock, budget and
per-project enablement), never by the shared sweep, and it is not searchable
through `knowledge.semantic_search` (no `SOURCE_KIND_READS` entry): only
`project_documents.content_search` reads it, under the PDI reads' own guards.
Its chunks are the passage's exact slices (`domain.project_documents.content.
split_passage`, at most `MAX_CHUNK_CHARS`), each carrying the passage's own
locator and ordinal plus `start_char`/`end_char` offsets into the stored text,
never an invented page. Its chunking and normalisation version is
`PASSAGE_INDEX_VERSION`, carried as the source version, so a change to it
re-indexes only these passages, not every kind.

**Chunking** (`CHUNKING_VERSION`). Paragraph chunking packs blank-line-separated
paragraphs into chunks of at most `MAX_CHUNK_CHARS` characters, splitting only a
paragraph that is itself longer (at a line, then a sentence, then a hard cut).
Markdown chunking does the same but starts a new chunk at every heading. A change to
either is a new `CHUNKING_VERSION`, which re-indexes every source.

**Mail cleaning.** The stored searchable text already has quoted reply chains and
disclaimers cut (`domain.communications.search_text`); this removes URL-defense
banners (`ZjQcmQRYFpfptBannerStart` ... `ZjQcmQRYFpfptBannerEnd`) and cuts a quoted
tail again, which is idempotent on already-cut text. Mail whose subject is one of
the owner's self-generated digests is derived. Calendar protocol mail (an acceptance,
a decline, an invitation, a cancellation, a meeting forward) is not indexed at all: it
restates the meeting record (indexed as `meeting`) and, ranked on its subject alone,
crowds substantive mail out of a search.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Final

from my_pa.domain.communications.search_text import strip_quoted_chain
from my_pa.domain.project_documents.content import split_passage

__all__ = [
    "CALENDAR_MAIL_SUBJECT_PATTERN",
    "CHUNKING_VERSION",
    "DERIVED_MAIL_SUBJECTS",
    "INDEXED_KINDS",
    "LOCAL_ONLY_GATED_KINDS",
    "MAX_CHUNK_CHARS",
    "OWN_STEP_KINDS",
    "PASSAGE_INDEX_VERSION",
    "Chunk",
    "SemanticSourceKind",
    "SourceDocument",
    "chunk_markdown",
    "chunk_paragraphs",
    "chunk_transcript",
    "clean_mail_text",
    "document_chunks",
    "is_calendar_mail",
    "is_derived_mail",
    "strip_url_defense_banners",
]

#: The chunking rules' version. Stored on every chunk; a change re-indexes everything.
CHUNKING_VERSION: Final = "chunks_v1"
#: The longest chunk, in characters (code points).
MAX_CHUNK_CHARS: Final = 2000


class SemanticSourceKind(StrEnum):
    """Every source kind the index may hold (the stored CHECK's vocabulary)."""

    COMMUNICATION_MESSAGE = "communication_message"
    MEETING = "meeting"
    MEETING_NOTE = "meeting_note"
    MEETING_PREP = "meeting_prep"
    MEETING_TRANSCRIPT = "meeting_transcript"
    CONSTRAINT = "constraint"
    TASK = "task"
    CAPTURE = "capture"
    ENTITY = "entity"
    KNOWLEDGE_ASSERTION = "knowledge_assertion"
    MANAGED_DOCUMENT = "managed_document"
    FILE = "file"
    INTELLIGENCE_ARTIFACT = "intelligence_artifact"
    SCHEDULE_ACTIVITY = "schedule_activity"
    #: WP-SUS-1: one item of the current export of a standup tracking list.
    STANDUP_ITEM = "standup_item"
    #: WP-PDI-4: one admitted, current, captured project document passage.
    PROJECT_DOCUMENT_PASSAGE = "project_document_passage"


#: Subjects of mail the owner's own automations send: the index marks them derived.
#: Matched case-insensitively as a prefix of the subject after any `RE:`/`FW:` marks.
DERIVED_MAIL_SUBJECTS: Final = (
    "constraints log update",
    "daily brief",
    "sharepoint index update",
    "update proposals",
    "daily executive briefing",
    # The owner's AI assistants mail their own briefings into the mailbox, most of
    # them with no sender recorded, so the subject is the only handle.
    "daily comms briefing",
    "pcc daily briefing",
    "today's briefing",
    "abacus ai agent:",
)

#: Subject prefixes of calendar protocol mail, never indexed (the same prefixes the
#: constraint-signal rule skips). One pattern, read by Python and by PostgreSQL `~*`:
#: it uses only syntax both share.
CALENDAR_MAIL_SUBJECT_PATTERN: Final = (
    r"^\s*(accepted|declined|tentative|canceled|cancelled|updated invitation|invitation|"
    r"meeting forward notification)\s*:"
)
_CALENDAR_MAIL: Final = re.compile(CALENDAR_MAIL_SUBJECT_PATTERN, re.IGNORECASE)

_REPLY_MARKS: Final = re.compile(r"^(?:\s*(?:re|fw|fwd)\s*:\s*)+", re.IGNORECASE)
_BANNER: Final = re.compile(
    r"ZjQcmQRYFpfptBannerStart.*?ZjQcmQRYFpfptBannerEnd[ \t]*\n?", re.DOTALL
)
#: An unterminated banner (the end marker cut off) runs to the end of its paragraph.
_BANNER_OPEN: Final = re.compile(r"ZjQcmQRYFpfptBannerStart.*?(?:\n\s*\n|\Z)", re.DOTALL)
_HEADING: Final = re.compile(r"^#{1,6}\s")
_BLANK_LINES: Final = re.compile(r"\n\s*\n")
_SENTENCE_END: Final = re.compile(r"(?<=[.!?])\s+")
_BLANK_RUN: Final = re.compile(r"\n{3,}")
#: A transcript utterance stamp, `[hh:mm:ss]` or `[mm:ss]`, at the start of a stripped
#: line: the same grammar as `domain.meeting.transcript`'s parser.
_STAMP: Final = re.compile(
    r"\A\[(?:(?P<h>\d{1,4}):(?P<hm>[0-5]\d)|(?P<m>\d{1,5})):(?P<s>[0-5]\d)\]"
)

#: The byte-order mark the transcript parser drops from the start of a text.
_BOM: Final = "\ufeff"

#: One line of a transcript, without its terminator (LF, CRLF or a lone CR).
_LINE: Final = re.compile(r"[^\r\n]+")

type _Chunker = Callable[["SourceDocument"], list[tuple[str, Mapping[str, object] | None]]]


@dataclass(frozen=True, slots=True)
class SourceDocument:
    """One current source version, as the index sees it: its text and its filters."""

    kind: SemanticSourceKind
    source_id: str
    source_version: str
    title: str | None = field(repr=False)
    body: str = field(repr=False)
    derived: bool
    project_id: str | None = None
    item_time: datetime | None = None
    locator: Mapping[str, object] | None = None


@dataclass(frozen=True, slots=True)
class Chunk:
    """One piece of a document's text, numbered from 0, with an optional locator."""

    chunk_no: int
    text: str = field(repr=False)
    locator: Mapping[str, object] | None = None


def strip_url_defense_banners(text: str) -> str:
    """Remove URL-defense banners; an unterminated one runs to the end of its paragraph."""
    text = _BANNER.sub("", text)
    return _BANNER_OPEN.sub("\n\n", text)


def clean_mail_text(text: str) -> str:
    """A mail body with banners removed, a quoted tail cut and blank runs collapsed."""
    cleaned = strip_url_defense_banners(text)
    cleaned, _flag = strip_quoted_chain(cleaned)
    return _BLANK_RUN.sub("\n\n", cleaned).strip()


def is_calendar_mail(subject: str | None) -> bool:
    """True when a subject is calendar protocol mail, which the index never holds."""
    return bool(subject) and _CALENDAR_MAIL.match(subject or "") is not None


def is_derived_mail(subject: str | None) -> bool:
    """True when a subject is one of the owner's self-generated digests."""
    if not subject:
        return False
    bare = _REPLY_MARKS.sub("", subject).strip().lower()
    return bare.startswith(DERIVED_MAIL_SUBJECTS)


def _split_long(paragraph: str, limit: int) -> list[str]:
    """Cut one over-long paragraph at lines, then sentences, then hard at `limit`."""
    units: list[str] = []
    for line in paragraph.split("\n"):
        if len(line) <= limit:
            units.append(line)
            continue
        for sentence in _SENTENCE_END.split(line):
            if len(sentence) <= limit:
                units.append(sentence)
            else:
                units.extend(sentence[at : at + limit] for at in range(0, len(sentence), limit))
    return _pack(units, limit, joiner="\n")


def _pack(units: list[str], limit: int, *, joiner: str) -> list[str]:
    """Greedily join units into pieces of at most `limit` characters."""
    packed: list[str] = []
    current = ""
    for unit in (unit.strip() for unit in units):
        if not unit:
            continue
        candidate = f"{current}{joiner}{unit}" if current else unit
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            packed.append(current)
        current = unit
    if current:
        packed.append(current)
    return packed


def chunk_paragraphs(text: str, limit: int = MAX_CHUNK_CHARS) -> list[str]:
    """Pack paragraphs into chunks of at most `limit` characters; empty text has none."""
    pieces: list[str] = []
    for paragraph in _BLANK_LINES.split(text):
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        pieces.extend(_split_long(paragraph, limit) if len(paragraph) > limit else [paragraph])
    return _pack(pieces, limit, joiner="\n\n")


def chunk_markdown(text: str, limit: int = MAX_CHUNK_CHARS) -> list[str]:
    """Like `chunk_paragraphs`, but every heading starts a new chunk."""
    sections: list[list[str]] = [[]]
    for line in text.splitlines():
        if _HEADING.match(line) and any(part.strip() for part in sections[-1]):
            sections.append([])
        sections[-1].append(line)
    chunks: list[str] = []
    for section in sections:
        chunks.extend(chunk_paragraphs("\n".join(section), limit))
    return chunks


def _compose(document: SourceDocument, body: str) -> str:
    title = (document.title or "").strip()
    body = body.strip()
    if title and body:
        return f"{title}\n\n{body}"
    return title or body


def _mail(document: SourceDocument) -> list[str]:
    return chunk_paragraphs(_compose(document, clean_mail_text(document.body)))


def _paragraphs(document: SourceDocument) -> list[str]:
    return chunk_paragraphs(_compose(document, document.body))


def _markdown(document: SourceDocument) -> list[str]:
    return chunk_markdown(_compose(document, document.body))


@dataclass(frozen=True, slots=True)
class _Utterance:
    """One utterance's span in the stored transcript text and its offset in seconds."""

    start: int
    end: int
    seconds: int


def _utterance_spans(text: str) -> list[_Utterance]:
    """Every utterance line's span: from its stamp to the last non-blank character
    before the next utterance (continuation lines belong to it). Code-point offsets
    into `text` exactly as stored; text before the first utterance is not part of any.
    """
    starts: list[tuple[int, int]] = []
    for line in _LINE.finditer(text):
        raw = line.group(0)
        if line.start() == 0 and raw.startswith(_BOM):
            raw = raw[1:]  # the parser drops a leading BOM of the whole text only
        content = raw.lstrip()  # `str.strip` semantics, as the parser's `raw.strip()`
        match = _STAMP.match(content)
        if match is not None:
            starts.append((line.end() - len(content), _stamp_seconds(match)))
    spans: list[_Utterance] = []
    for index, (start, seconds) in enumerate(starts):
        limit = starts[index + 1][0] if index + 1 < len(starts) else len(text)
        end = start + len(text[start:limit].rstrip())
        spans.append(_Utterance(start, end, seconds))
    return spans


def _stamp_seconds(match: re.Match[str]) -> int:
    seconds = int(match.group("s"))
    if match.group("h") is not None:
        return int(match.group("h")) * 3600 + int(match.group("hm")) * 60 + seconds
    return int(match.group("m")) * 60 + seconds


def chunk_transcript(
    text: str, limit: int = MAX_CHUNK_CHARS
) -> list[tuple[str, Mapping[str, object]]]:
    """Pack whole utterances into chunks of about `limit` characters.

    A chunk never starts or ends inside an utterance: an utterance longer than
    `limit` is a chunk of its own. Each chunk is the exact slice of `text` it
    covers, with its locator: `start_char`/`end_char` (code points, end exclusive)
    and `start_seconds`/`end_seconds` (the first and last utterance's stamp).
    """
    chunks: list[tuple[str, Mapping[str, object]]] = []
    group: list[_Utterance] = []

    def close() -> None:
        if not group:
            return
        start, end = group[0].start, group[-1].end
        chunks.append(
            (
                text[start:end],
                {
                    "start_char": start,
                    "end_char": end,
                    "start_seconds": group[0].seconds,
                    "end_seconds": group[-1].seconds,
                },
            )
        )
        group.clear()

    for utterance in _utterance_spans(text):
        if group and utterance.end - group[0].start > limit:
            close()
        group.append(utterance)
    close()
    return chunks


def _plain(chunker: Callable[[SourceDocument], list[str]]) -> _Chunker:
    """A chunker whose chunks carry the document's own locator."""

    def chunk(document: SourceDocument) -> list[tuple[str, Mapping[str, object] | None]]:
        return [(text, document.locator) for text in chunker(document)]

    return chunk


def _transcript(document: SourceDocument) -> list[tuple[str, Mapping[str, object] | None]]:
    return list(chunk_transcript(document.body))


#: WP-PDI-4: the passage chunker and normalisation version (the exact slices of
#: `split_passage` at `MAX_CHUNK_CHARS`, no rewriting). Stored as every passage
#: chunk's source version: a change re-indexes the passages and nothing else.
PASSAGE_INDEX_VERSION: Final = "pdi_passage_v1"


def _passage(document: SourceDocument) -> list[tuple[str, Mapping[str, object] | None]]:
    """A captured passage's exact slices, each with its offsets into the stored text.

    The text is never rewritten (no title, no cleaning): a chunk is
    `body[start:end]`, so a hit maps back to the passage's own locator and an
    exact excerpt of the stored text.
    """
    own = dict(document.locator or {})
    body = document.body
    if not body.strip():
        return []
    return [
        (body[start:end], {**own, "start_char": start, "end_char": end})
        for start, end in split_passage(body, MAX_CHUNK_CHARS)
        if body[start:end].strip()
    ]


#: How each indexed kind's text is cut. A kind is indexed exactly when it is here.
_CHUNKERS: Final[Mapping[SemanticSourceKind, _Chunker]] = MappingProxyType(
    {
        SemanticSourceKind.COMMUNICATION_MESSAGE: _plain(_mail),
        SemanticSourceKind.MEETING: _plain(_paragraphs),
        SemanticSourceKind.MEETING_NOTE: _plain(_markdown),
        SemanticSourceKind.MEETING_PREP: _plain(_markdown),
        SemanticSourceKind.MEETING_TRANSCRIPT: _transcript,
        SemanticSourceKind.CONSTRAINT: _plain(_paragraphs),
        SemanticSourceKind.TASK: _plain(_paragraphs),
        SemanticSourceKind.CAPTURE: _plain(_paragraphs),
        SemanticSourceKind.ENTITY: _plain(_paragraphs),
        SemanticSourceKind.KNOWLEDGE_ASSERTION: _plain(_paragraphs),
        SemanticSourceKind.INTELLIGENCE_ARTIFACT: _plain(_markdown),
        SemanticSourceKind.SCHEDULE_ACTIVITY: _plain(_paragraphs),
        SemanticSourceKind.STANDUP_ITEM: _plain(_paragraphs),
        SemanticSourceKind.PROJECT_DOCUMENT_PASSAGE: _passage,
    }
)

#: The kinds the sweep indexes today, in the order it visits them.
INDEXED_KINDS: Final = tuple(kind for kind in SemanticSourceKind if kind in _CHUNKERS)

#: Kinds indexed by their own cycles step, never by the shared sweep (module docstring).
OWN_STEP_KINDS: Final = frozenset({SemanticSourceKind.PROJECT_DOCUMENT_PASSAGE})

#: Kinds indexed only when the owner opts in (`MY_PA_LOCAL_MODEL_INDEX_CAPTURES`).
#: Capture versions carry `processing_policy=local_only` with "no model call"
#: wording under decision P00-OD-006 (the owner ruled on 2026-12-05 that their Mac
#: over the tailnet counts as local; the code default stays off and a deployment opts
#: in); knowledge assertions are derived from capture records, so they follow the same
#: gate. While the gate is off, the sweep reads none of them and deletes whatever it
#: holds for them.
LOCAL_ONLY_GATED_KINDS: Final = frozenset(
    {SemanticSourceKind.CAPTURE, SemanticSourceKind.KNOWLEDGE_ASSERTION}
)


def document_chunks(document: SourceDocument) -> tuple[Chunk, ...]:
    """The document's chunks under its kind's rule; a document with no text has none."""
    chunker = _CHUNKERS.get(document.kind)
    if chunker is None:
        raise ValueError(f"source kind {document.kind.value} is not indexed")
    return tuple(
        Chunk(chunk_no=number, text=text, locator=locator)
        for number, (text, locator) in enumerate(chunker(document))
    )

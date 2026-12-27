"""Whole-document enrichment of staged project documents, the pure half (EIX-1, PDI 7b).

The input is WP-PDI-10's privately staged passages of one exact scoped document
version: (Principal, project, SHA-256 of the stable bytes, extractor id and
profile version). The output is a **whole-document summary** (model-written,
cited, always labelled a model summary), **key facts** (literal values tied to
the exact passage span that prints them) and a **coverage** record: what share
of the document's characters, passages, parts and sections the model read.

**Every section is read** (owner rule: size limits pace the work across passes
and never cut content). The planner (`plan_document`) cuts the usable passages,
in ordinal order, into chunks whose **whole prompt** is at most `chunk_chars`
characters: each passage is shown as a block (`passage_block`: the
`[label] (locator)` line, then its text) and the planner counts the head,
every block and every separator, so no prompt it plans is longer (the calls
send `chunk_chars` as the runtime's input bound, so a cut input is reported,
never silent). A passage too long for one prompt is split on whitespace
(`content.split_passage`, the indexing splitter), each part labelled
`P<ordinal>.<part>`, every other passage `P<ordinal>`. Two tiers:

* *whole* -- the document and its outline fit one synthesis prompt: one call
  reads all of it;
* *hierarchical* -- every chunk gets a notes call, then one synthesis call reads
  every chunk's notes (labelled `C<n>`, each mapped to its passages) and the
  deterministic outline. Notes too long for one call are first folded into
  digests (`G<level>.<n>`, `digest_groups`), level by level, never cut.

**A part the model cannot read** (its notes answer is refused or the call
fails while the runtime answers) does not stop the document: the part is
recorded as failed (`ChunkRecord.read` false, its `failures` counted) and the
other parts are read. It is tried again at later passes, at most
`MAX_PART_FAILURES` times; then it is *unreadable*, the synthesis runs over the
parts that were read, and the gap is shown (`Coverage.chunks_failed`, the scope
line). Such a document is never `complete`.

Notes calls run in a **balanced order** (`balanced_order`): across the
document's sections (`section_of`: a page group, sheet, slide group, table,
e-mail part or archive member, else a fixed window of passages), first, last,
then alternating inward, so a document interrupted mid-way is still read
end to end. Notes persist per chunk, so a pass that runs out of budget resumes
exactly where it stopped. Synthesis runs when every chunk has notes; a
document of more than `max_chunks` chunks is synthesised once that many are
read, with its unread part a visible gap (`Coverage.scope`), and again when the
rest is read.

**Facts** are merged (`merge_facts`): the same kind, subject, value, unit and
condition is one fact with every evidence span. For a single-valued kind
(`SINGLE_VALUED`: an amount, date, percentage, duration, quantity or
identifier), the same kind, subject and condition with different values are
each kept and share a `conflict_group`; several parties, places or
requirements of one subject are not a conflict. Nothing reconciles them.

Nothing here reads a file, the database or a model. Staged text is untrusted
evidence: it is matched, never interpreted or executed.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from typing import Final

from my_pa.domain.project_documents.classification import (
    MAX_OUTLINE_VALUE,
    Evidence,
    Passage,
)
from my_pa.domain.project_documents.classification import (
    _outline_values as outline_values,
)
from my_pa.domain.project_documents.content import split_passage

__all__ = [
    "BLOCK_SEPARATOR",
    "CLAIMABLE",
    "ENRICHER_ID",
    "ENRICHER_VERSION",
    "MAX_OUTLINE_CHARS",
    "MAX_PART_FAILURES",
    "PASSAGES_HEAD",
    "SECTION_WINDOW",
    "SINGLE_VALUED",
    "Candidate",
    "Chunk",
    "ChunkRecord",
    "Coverage",
    "EnrichmentKey",
    "Fact",
    "FactKind",
    "JobRow",
    "JobState",
    "Modality",
    "ModelState",
    "Piece",
    "Plan",
    "Polarity",
    "RunResult",
    "StoredFact",
    "Summary",
    "Tier",
    "Unit",
    "balanced_order",
    "chunk_units",
    "coverage_of",
    "digest_groups",
    "due",
    "fact_id",
    "merge_facts",
    "outline_block",
    "outline_of",
    "passage_block",
    "plan_document",
    "schedule",
    "section_of",
    "units_chars",
]

#: The enricher's id and version. Bump the version to re-enrich every document
#: (the job key names it).
ENRICHER_ID: Final = "pdi-enrich"
ENRICHER_VERSION: Final = "pdi-enrich-v1"
#: A section is a fixed window of this many passages when the locator names none.
SECTION_WINDOW: Final = 20
#: Pages (or slides) one section groups.
PAGES_PER_SECTION: Final = 10
#: The most characters of deterministic outline one synthesis call is shown.
MAX_OUTLINE_CHARS: Final = 4000
#: How many failed notes calls one part gets before it is unreadable.
MAX_PART_FAILURES: Final = 3
#: The head of a prompt that shows passages (notes, and the whole tier's synthesis).
PASSAGES_HEAD: Final = "Passages:\n\n"
#: Between two shown blocks.
BLOCK_SEPARATOR: Final = "\n\n"

#: `(project_id, sha256, extractor_id, extractor_version, enricher_id, enricher_version)`.
type EnrichmentKey = tuple[str, str, str, str, str, str]


class JobState(StrEnum):
    """Where one enrichment job is."""

    #: Waiting for its first notes or synthesis call (new, or reset).
    QUEUED = "queued"
    #: Picked for the running pass (holds a lease; not started).
    CLAIMED = "claimed"
    #: Being enriched (holds a lease).
    ENRICHING = "enriching"
    #: Some chunks have notes; the synthesis has not run yet.
    PARTIAL = "partial"
    #: Summarised (`complete`, or an over-cap document with a visible gap).
    ENRICHED = "enriched"
    #: No usable passage: nothing for the model to read.
    EMPTY = "empty"
    #: The job itself failed `MAX_FAILURES` times (`retries_exhausted`).
    FAILED = "failed"


#: The resting states a pass may claim.
CLAIMABLE: Final = (JobState.QUEUED, JobState.PARTIAL, JobState.ENRICHED)


class ModelState(StrEnum):
    """The model stage of one job (as classification's)."""

    #: More to read or to synthesise: due at the next pass with budget.
    PENDING = "pending"
    #: Waiting for `model_next_attempt_at` (the runtime was down, or a call failed).
    RETRY = "retry"
    #: Every chunk read and the synthesis stored.
    DONE = "done"
    #: Calls failed `MAX_MODEL_FAILURES` times in a row while the runtime answered.
    EXHAUSTED = "exhausted"
    #: Answers would not parse `MAX_MODEL_FAILURES` times in a row.
    BAD_OUTPUT = "bad_output"


class Tier(StrEnum):
    WHOLE = "whole"
    HIERARCHICAL = "hierarchical"


class FactKind(StrEnum):
    AMOUNT = "amount"
    DATE = "date"
    QUANTITY = "quantity"
    IDENTIFIER = "identifier"
    PARTY = "party"
    PLACE = "place"
    REQUIREMENT = "requirement"
    DURATION = "duration"
    PERCENTAGE = "percentage"
    OTHER = "other"


class Modality(StrEnum):
    STATED = "stated"
    REQUIREMENT = "requirement"
    CONDITIONAL_REQUIREMENT = "conditional_requirement"
    PLANNED = "planned"
    PROPOSED = "proposed"
    HISTORICAL = "historical"
    UNKNOWN = "unknown"


class Polarity(StrEnum):
    AFFIRMED = "affirmed"
    NEGATED = "negated"


#: The kinds one subject (under one condition) has one value of: two different
#: values are a conflict. A subject may have many parties, places, requirements
#: or other facts, so those never conflict.
SINGLE_VALUED: Final = frozenset(
    {
        FactKind.AMOUNT,
        FactKind.DATE,
        FactKind.PERCENTAGE,
        FactKind.DURATION,
        FactKind.QUANTITY,
        FactKind.IDENTIFIER,
    }
)


# --- sections and the planner ---------------------------------------------------------

_PAGE: Final = re.compile(r"^(?:image )?pages? (\d+)")
_SLIDE: Final = re.compile(r"^slide (\d+)")
_SHEET: Final = re.compile(r"^(.+?)!")
_TABLE: Final = re.compile(r"^(table \d+)")
_PART: Final = re.compile(r"^(body|subject|header|attachment[:-]\d+)")


def section_of(locator: str, ordinal: int, window: int = SECTION_WINDOW) -> str:
    """The section a passage belongs to, from its locator (or a window of passages).

    A member of an archive or message (`member#inner`) is its own section family:
    the member, then the inner locator's section. Pages and slides group by
    `PAGES_PER_SECTION`; a worksheet, table or e-mail part is one section.
    """
    member, _, inner = locator.rpartition("#")
    prefix = f"{member}#" if member else ""
    text = inner.strip()
    lowered = text.lower()
    for pattern, noun in ((_PAGE, "pages"), (_SLIDE, "slides")):
        found = pattern.match(lowered)
        if found is not None:
            group = (int(found.group(1)) - 1) // PAGES_PER_SECTION
            first = group * PAGES_PER_SECTION + 1
            return f"{prefix}{noun} {first}-{first + PAGES_PER_SECTION - 1}"
    sheet = _SHEET.match(text)
    if sheet is not None:
        return f"{prefix}sheet {sheet.group(1)}"
    for pattern in (_TABLE, _PART):
        found = pattern.match(lowered)
        if found is not None:
            return f"{prefix}{found.group(1)}"
    if member:
        return f"{prefix}"
    return f"passages window {max(0, ordinal - 1) // window + 1}"


@dataclass(frozen=True, slots=True)
class Piece:
    """One labelled part of a usable passage: all of it, or one split part."""

    label: str
    ordinal: int
    locator: str
    #: The part's span in the passage's text.
    start: int
    end: int
    section: str
    text: str = field(repr=False)
    #: The passage's first non-empty line (its heading, for subject support).
    heading: str = field(default="", repr=False)


@dataclass(frozen=True, slots=True)
class Chunk:
    """Consecutive pieces of at most `chunk_chars` characters; index from 0."""

    index: int
    pieces: tuple[Piece, ...] = field(repr=False)

    @property
    def label(self) -> str:
        return f"C{self.index + 1}"

    @property
    def first_ordinal(self) -> int:
        return self.pieces[0].ordinal

    @property
    def last_ordinal(self) -> int:
        return self.pieces[-1].ordinal

    @property
    def chars(self) -> int:
        return sum(len(piece.text) for piece in self.pieces)

    @property
    def section(self) -> str:
        return self.pieces[0].section


@dataclass(frozen=True, slots=True)
class Plan:
    """The whole document cut into chunks, and the order notes calls read them in."""

    tier: Tier
    chunk_chars: int
    chunks: tuple[Chunk, ...] = field(repr=False)
    order: tuple[int, ...]
    chars_total: int
    passages_total: int
    sections: tuple[str, ...]
    #: The passages of each section, and the chunks each passage's pieces are in.
    passage_chunks: Mapping[int, frozenset[int]] = field(repr=False)
    section_passages: Mapping[str, frozenset[int]] = field(repr=False)

    @property
    def marker(self) -> str:
        """The plan's identity: stored chunk notes are valid only under the same plan."""
        shape = ";".join(f"{c.pieces[0].label}-{c.pieces[-1].label}:{c.chars}" for c in self.chunks)
        digest = hashlib.sha256(f"{self.chunk_chars}|{shape}".encode()).hexdigest()[:24]
        return f"{self.tier.value}:{len(self.chunks)}:{digest}"


def _heading(text: str) -> str:
    for line in text.splitlines():
        if line.strip():
            return " ".join(line.split())[:200]
    return ""


def passage_block(label: str, locator: str, text: str) -> str:
    """How one passage piece is shown in a prompt (the planner counts exactly this)."""
    return f"[{label}] ({locator})\n{text}"


def _cost(piece: Piece) -> int:
    """The prompt characters one piece takes: its block and one separator."""
    return len(passage_block(piece.label, piece.locator, piece.text)) + len(BLOCK_SEPARATOR)


#: A prompt of shown blocks is its head and the blocks joined by separators: the
#: head minus the one separator the last block does not have, plus every cost.
_PROMPT_BASE: Final = len(PASSAGES_HEAD) - len(BLOCK_SEPARATOR)


def _pieces(passages: Sequence[Passage], chunk_chars: int) -> list[Piece]:
    found: list[Piece] = []
    for passage in sorted(passages, key=lambda p: p.ordinal):
        if not passage.text.strip():
            continue
        section = section_of(passage.locator, passage.ordinal)
        heading = _heading(passage.text)
        whole = len(passage_block(f"P{passage.ordinal}", passage.locator, passage.text))
        if len(PASSAGES_HEAD) + whole <= chunk_chars:
            found.append(
                Piece(
                    f"P{passage.ordinal}",
                    passage.ordinal,
                    passage.locator,
                    0,
                    len(passage.text),
                    section,
                    passage.text,
                    heading,
                )
            )
            continue
        # A part's label is at most `P<ordinal>.<len(text)>` long: its text gets what the
        # head and that block line leave (a locator is at most 300 characters, and the
        # configured `chunk_chars` at least 4,000, so there is always room).
        widest = len(passage_block(f"P{passage.ordinal}.{len(passage.text)}", passage.locator, ""))
        room = max(1, chunk_chars - len(PASSAGES_HEAD) - widest)
        for part, (start, end) in enumerate(split_passage(passage.text, room), 1):
            found.append(
                Piece(
                    f"P{passage.ordinal}.{part}",
                    passage.ordinal,
                    passage.locator,
                    start,
                    end,
                    section,
                    passage.text[start:end],
                    heading,
                )
            )
    return found


def balanced_order(chunks: Sequence[Chunk]) -> tuple[int, ...]:
    """Chunk indexes in notes order: across sections first, last, then inward, alternating.

    Each section's own chunks stay in document order; one chunk is taken from each
    section in turn, so any prefix of the order is spread over the whole document.
    """
    by_section: dict[str, list[int]] = {}
    for chunk in chunks:
        by_section.setdefault(chunk.section, []).append(chunk.index)
    names = list(by_section)
    ranked: list[str] = []
    low, high = 0, len(names) - 1
    while low <= high:
        ranked.append(names[low])
        if high != low:
            ranked.append(names[high])
        low, high = low + 1, high - 1
    queues = [by_section[name] for name in ranked]
    order: list[int] = []
    position = 0
    while queues:
        for queue in queues:
            order.append(queue[position])
        position += 1
        queues = [queue for queue in queues if position < len(queue)]
    return tuple(order)


def plan_document(passages: Sequence[Passage], chunk_chars: int) -> Plan:
    """The plan for one document's usable passages (module docstring).

    Each chunk's notes prompt (`PASSAGES_HEAD` and its blocks) is at most
    `chunk_chars` characters. The document is *whole* when the synthesis prompt
    (the outline block, then the same passages) fits `chunk_chars` too.
    """
    if chunk_chars < 1:
        raise ValueError("chunk_chars must be positive")
    pieces = _pieces(passages, chunk_chars)
    chunks: list[Chunk] = []
    current: list[Piece] = []
    size = _PROMPT_BASE
    for piece in pieces:
        if current and size + _cost(piece) > chunk_chars:
            chunks.append(Chunk(len(chunks), tuple(current)))
            current, size = [], _PROMPT_BASE
        current.append(piece)
        size += _cost(piece)
    if current:
        chunks.append(Chunk(len(chunks), tuple(current)))
    whole = len(chunks) == 1 and (
        len(outline_block(outline_of(passages))) + _PROMPT_BASE + sum(map(_cost, pieces))
        <= chunk_chars
    )
    passage_chunks: dict[int, set[int]] = {}
    section_passages: dict[str, set[int]] = {}
    for chunk in chunks:
        for piece in chunk.pieces:
            passage_chunks.setdefault(piece.ordinal, set()).add(chunk.index)
            section_passages.setdefault(piece.section, set()).add(piece.ordinal)
    total = sum(len(piece.text) for piece in pieces)
    return Plan(
        tier=Tier.WHOLE if whole or not chunks else Tier.HIERARCHICAL,
        chunk_chars=chunk_chars,
        chunks=tuple(chunks),
        order=balanced_order(chunks),
        chars_total=total,
        passages_total=len(passage_chunks),
        sections=tuple(section_passages),
        passage_chunks={k: frozenset(v) for k, v in passage_chunks.items()},
        section_passages={k: frozenset(v) for k, v in section_passages.items()},
    )


def outline_of(passages: Sequence[Passage]) -> tuple[str, ...]:
    """The deterministic outline (WP-NIX-7a's rules), at most `MAX_OUTLINE_CHARS` in all.

    The outline is a reading aid for the synthesis call; the document's content
    is read in full through the chunks, never through the outline.
    """
    lines: list[str] = []
    left = MAX_OUTLINE_CHARS
    for value in outline_values(passages):
        line = f"{value.qualifier}: {value.value[:MAX_OUTLINE_VALUE]}"
        if len(line) + 1 > left:
            break
        lines.append(line)
        left -= len(line) + 1
    return tuple(lines)


def outline_block(outline: Sequence[str]) -> str:
    """How the outline heads a synthesis prompt (the planner and the synthesis count it)."""
    return "Outline:\n" + ("\n".join(f"- {line}" for line in outline) or "(none)") + "\n\n"


# --- coverage -------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Coverage:
    """What share of the document the model read (all counts over usable passages)."""

    tier: Tier
    chars_total: int
    chars_read: int
    passages_total: int
    passages_read: int
    chunks_total: int
    chunks_done: int
    sections_total: int
    sections_read: int
    #: Every chunk read and the synthesis over all of them stored.
    complete: bool
    #: Parts the model could not read (`MAX_PART_FAILURES` failed calls each).
    chunks_failed: int = 0

    @property
    def unread_chunks(self) -> int:
        """Parts not read yet and still to be tried (the unreadable ones excluded)."""
        return self.chunks_total - self.chunks_done - self.chunks_failed

    @property
    def scope(self) -> str:
        """The deterministic scope line stored with a summary; never written by the model."""
        if self.complete:
            noun = "passage" if self.passages_total == 1 else "passages"
            return f"Based on 100% of {self.passages_total} {noun}"
        share = 0 if self.chars_total == 0 else (self.chars_read * 100) // self.chars_total
        gaps: list[str] = []
        if self.unread_chunks or not self.chunks_failed:
            gaps.append(f"{self.unread_chunks} of {self.chunks_total} parts not yet read")
        if self.chunks_failed:
            gaps.append(f"{self.chunks_failed} of {self.chunks_total} parts could not be read")
        return f"Based on {min(share, 99)}% of the document; " + "; ".join(gaps)


def coverage_of(
    plan: Plan, done: Iterable[int], *, synthesized: bool, failed: Iterable[int] = ()
) -> Coverage:
    """Coverage of `plan` with the chunks `done` read (a whole-tier plan reads at synthesis)
    and the chunks `failed` given up as unreadable."""
    read = set(done)
    unreadable = set(failed) - read
    if plan.tier is Tier.WHOLE:
        read = {chunk.index for chunk in plan.chunks} if synthesized else set()
    chars = sum(plan.chunks[index].chars for index in read if index < len(plan.chunks))
    passages_read = {ordinal for ordinal, chunks in plan.passage_chunks.items() if chunks <= read}
    sections_read = sum(
        1 for ordinals in plan.section_passages.values() if ordinals <= passages_read
    )
    complete = synthesized and len(read) == len(plan.chunks)
    return Coverage(
        tier=plan.tier,
        chars_total=plan.chars_total,
        chars_read=chars,
        passages_total=plan.passages_total,
        passages_read=len(passages_read),
        chunks_total=len(plan.chunks),
        chunks_done=len(read),
        sections_total=len(plan.sections),
        sections_read=sections_read,
        complete=complete,
        chunks_failed=len(unreadable) if plan.tier is Tier.HIERARCHICAL else 0,
    )


# --- notes units and digests ----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Unit:
    """One labelled block of notes a synthesis or digest call reads (`C<n>`, `G<l>.<n>`)."""

    label: str
    level: int
    index: int
    first_ordinal: int
    last_ordinal: int
    text: str = field(repr=False)
    #: The lower labels it folds (a digest), empty for a chunk's notes.
    covers: tuple[str, ...] = ()

    @property
    def block(self) -> str:
        span = (
            f"P{self.first_ordinal}"
            if self.first_ordinal == self.last_ordinal
            else f"P{self.first_ordinal}-P{self.last_ordinal}"
        )
        return f"[{self.label}] (passages {span})\n{self.text}"


def units_chars(units: Sequence[Unit]) -> int:
    """The characters `units` take in a prompt (blocks and separators)."""
    return sum(len(unit.block) + 2 for unit in units)


def chunk_units(records: Iterable[ChunkRecord]) -> tuple[Unit, ...]:
    """The level-1 notes units of the parts read, in document order (a read chunk with
    no kept notes says so; an unread or unreadable part is no unit)."""
    found = sorted((r for r in records if r.level == 1 and r.read), key=lambda r: r.index)
    return tuple(
        Unit(
            f"C{record.index + 1}",
            1,
            record.index,
            record.first_ordinal,
            record.last_ordinal,
            record.notes_text or "(no notes kept for this part)",
        )
        for record in found
    )


def digest_groups(units: Sequence[Unit], budget: int) -> list[tuple[Unit, ...]]:
    """Consecutive units packed into groups of at most `budget` prompt characters.

    Every group holds at least one unit; a level of digests is needed only while
    `units_chars(units) > budget`.
    """
    groups: list[tuple[Unit, ...]] = []
    current: list[Unit] = []
    size = 0
    for unit in units:
        cost = len(unit.block) + 2
        if current and size + cost > budget:
            groups.append(tuple(current))
            current, size = [], 0
        current.append(unit)
        size += cost
    if current:
        groups.append(tuple(current))
    return groups


# --- facts ----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Fact:
    """One validated key fact, with the exact spans that print it."""

    kind: FactKind
    subject: str
    value: str
    unit: str | None
    date: date | None
    condition: str | None
    modality: Modality
    polarity: Polarity
    evidence: tuple[Evidence, ...]
    model: str
    prompt_version: str

    def __post_init__(self) -> None:
        if not self.evidence:
            raise ValueError("a fact carries its evidence")

    def to_json(self) -> dict[str, object]:
        return {
            "kind": self.kind.value,
            "subject": self.subject,
            "value": self.value,
            "unit": self.unit,
            "date": None if self.date is None else self.date.isoformat(),
            "condition": self.condition,
            "modality": self.modality.value,
            "polarity": self.polarity.value,
            "evidence": [ref.to_json() for ref in self.evidence],
            "model": self.model,
            "prompt_version": self.prompt_version,
        }

    @classmethod
    def from_json(cls, raw: Mapping[str, object]) -> Fact:
        def text(name: str) -> str | None:
            value = raw.get(name)
            return value if isinstance(value, str) else None

        evidence = raw.get("evidence")
        stamp = text("date")
        return cls(
            kind=FactKind(str(raw["kind"])),
            subject=str(raw["subject"]),
            value=str(raw["value"]),
            unit=text("unit"),
            date=None if stamp is None else date.fromisoformat(stamp),
            condition=text("condition"),
            modality=Modality(str(raw["modality"])),
            polarity=Polarity(str(raw["polarity"])),
            evidence=tuple(
                Evidence.from_json(item)
                for item in (evidence if isinstance(evidence, list) else [])
                if isinstance(item, Mapping)
            ),
            model=str(raw["model"]),
            prompt_version=str(raw["prompt_version"]),
        )


@dataclass(frozen=True, slots=True)
class StoredFact:
    """A merged fact as stored: its stable id and its conflict group, if any."""

    fact_id: str
    fact: Fact
    conflict_group: str | None = None


_SPACE: Final = re.compile(r"\s+")


def _norm(value: str | None) -> str:
    return "" if value is None else _SPACE.sub(" ", value).strip().casefold()


def _digest(parts: Sequence[str]) -> str:
    return hashlib.sha256(json.dumps(list(parts)).encode()).hexdigest()[:32]


def fact_id(key: EnrichmentKey, fact: Fact) -> str:
    """The stable digest of the job key and the fact's normalised identity."""
    return _digest(
        [
            *key,
            fact.kind.value,
            _norm(fact.subject),
            _norm(fact.value),
            _norm(fact.unit),
            _norm(fact.condition),
        ]
    )


def merge_facts(key: EnrichmentKey, facts: Iterable[Fact]) -> tuple[StoredFact, ...]:
    """Deduplicate on identity keeping every evidence span; mark conflicting values.

    The same (kind, subject, condition) of a `SINGLE_VALUED` kind with different
    values keeps each value and gives them one `conflict_group`; nothing chooses
    between them.
    """
    merged: dict[str, Fact] = {}
    for fact in facts:
        identity = fact_id(key, fact)
        kept = merged.get(identity)
        if kept is None:
            merged[identity] = fact
            continue
        spans = list(kept.evidence)
        seen = {(ref.passage, ref.start, ref.end) for ref in spans}
        for ref in fact.evidence:
            if (ref.passage, ref.start, ref.end) not in seen:
                spans.append(ref)
                seen.add((ref.passage, ref.start, ref.end))
        merged[identity] = _with_evidence(kept, tuple(spans))
    groups: dict[str, set[str]] = {}
    for identity, fact in merged.items():
        if fact.kind not in SINGLE_VALUED:
            continue
        topic = _digest([*key, fact.kind.value, _norm(fact.subject), _norm(fact.condition)])
        groups.setdefault(topic, set()).add(identity)
    conflict: dict[str, str] = {}
    for topic, members in groups.items():
        values = {(_norm(merged[m].value), _norm(merged[m].unit)) for m in members}
        if len(values) > 1:
            for member in members:
                conflict[member] = topic
    ordered = sorted(
        merged.items(),
        key=lambda item: (_first_passage(item[1]), item[1].kind.value, _norm(item[1].subject)),
    )
    return tuple(StoredFact(identity, fact, conflict.get(identity)) for identity, fact in ordered)


def _with_evidence(fact: Fact, evidence: tuple[Evidence, ...]) -> Fact:
    return Fact(
        fact.kind,
        fact.subject,
        fact.value,
        fact.unit,
        fact.date,
        fact.condition,
        fact.modality,
        fact.polarity,
        evidence,
        fact.model,
        fact.prompt_version,
    )


def _first_passage(fact: Fact) -> tuple[int, int]:
    first = fact.evidence[0]
    return (first.passage or 0, first.start or 0)


# --- the queue records ----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ChunkRecord:
    """One stored notes call (level 1) or digest (level 2 and up).

    A level-1 record with `read` false is a part whose notes call failed
    `failures` times (no notes, no facts); at `MAX_PART_FAILURES` it is
    unreadable and is not tried again under this plan.
    """

    level: int
    index: int
    first_ordinal: int
    last_ordinal: int
    chars: int
    notes_text: str | None
    #: The labels the notes cite (`P..` for a chunk, `C..`/`G..` for a digest).
    notes_evidence: tuple[str, ...] = ()
    facts: tuple[Fact, ...] = field(default=(), repr=False)
    covers: tuple[str, ...] = ()
    prompt_version: str = ""
    model: str = ""
    done_at: datetime | None = None
    read: bool = True
    #: The failed notes calls of this part (kept once it is read).
    failures: int = 0

    @property
    def unreadable(self) -> bool:
        return not self.read and self.failures >= MAX_PART_FAILURES


@dataclass(frozen=True, slots=True)
class JobRow:
    """One enrichment job as stored (the fields the pass decides on)."""

    key: EnrichmentKey
    status: JobState
    input_marker: str
    attempts: int = 0
    failures: int = 0
    next_attempt_at: datetime | None = None
    plan_marker: str | None = None
    model_state: ModelState = ModelState.PENDING
    model_failures: int = 0
    model_outages: int = 0
    model_next_attempt_at: datetime | None = None
    prompt_version: str | None = None
    model: str | None = None
    chunks_total: int = 0
    chunks_done: int = 0
    complete: bool = False
    #: A summary is stored (complete, or an over-cap document's first synthesis).
    synthesized: bool = False

    @property
    def identity(self) -> tuple[str, str] | None:
        """The (prompt version, model) its stored work was made under, if any."""
        if self.prompt_version is None or self.model is None:
            return None
        return (self.prompt_version, self.model)


def due(job: JobRow, now: datetime) -> bool:
    """Whether a resting job's model work may run now.

    A queued or partial job, and an enriched one with chunks still unread, are
    due while their model stage is `pending`, or `retry` once its time came.
    `exhausted` and `bad_output` wait for another prompt version or model (the
    pass resets the job then); `empty`, `failed` and leased jobs are never due.
    """
    if job.status not in CLAIMABLE:
        return False
    if job.status is JobState.ENRICHED and job.complete:
        return False
    if job.next_attempt_at is not None and job.next_attempt_at > now:
        return False
    if job.model_state is ModelState.PENDING:
        return True
    if job.model_state is ModelState.RETRY:
        return job.model_next_attempt_at is None or job.model_next_attempt_at <= now
    return False


@dataclass(frozen=True, slots=True)
class Candidate:
    """One due job and the observation that ranks it."""

    key: EnrichmentKey
    job: JobRow
    extraction_passages: int
    drive_id: str
    path: str
    verified: bool
    fresh: bool
    seen_at: datetime

    @property
    def library(self) -> tuple[str, str]:
        return (self.key[0], self.drive_id)

    @property
    def tier(self) -> tuple[int, int, int]:
        # Verified bindings first, then new or changed, then fresh work before retries.
        job = self.job
        retry = job.failures > 0 or job.model_outages > 0 or job.model_failures > 0
        return (0 if self.verified else 1, 0 if self.fresh else 1, 1 if retry else 0)


def schedule(candidates: Sequence[Candidate]) -> list[Candidate]:
    """Candidates in pick order: by tier, round-robin across libraries within a tier.

    The same order as `classification.schedule` (verified current first, new or
    changed before backfill, fresh work before retries), over this queue's rows.
    """
    tiers: dict[tuple[int, int, int], dict[tuple[str, str], list[Candidate]]] = {}
    for candidate in sorted(
        candidates, key=lambda c: (c.tier, c.library, c.seen_at, c.path, c.key)
    ):
        tiers.setdefault(candidate.tier, {}).setdefault(candidate.library, []).append(candidate)
    ordered: list[Candidate] = []
    for tier in sorted(tiers):
        queues = list(tiers[tier].values())
        index = 0
        while queues:
            for queue in queues:
                ordered.append(queue[index])
            index += 1
            queues = [queue for queue in queues if index < len(queue)]
    return ordered


@dataclass(frozen=True, slots=True)
class Summary:
    """A stored synthesis: the model's text (or none kept), its scope and its citations."""

    text: str | None
    #: The deterministic scope line (`Coverage.scope`), never the model's.
    scope: str
    #: Each cited label with the first and last passage ordinal it stands for.
    evidence: tuple[Mapping[str, object], ...] = ()
    topics: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RunResult:
    """One finished run of a job: its new state, the work it stored, and its timing."""

    status: JobState
    reason: str | None
    model_state: ModelState | None
    model_failures: int
    model_outages: int
    model_next_attempt_at: datetime | None
    #: A counted failure of the job itself (a fault outside the model calls).
    failure: bool
    next_attempt_at: datetime | None
    prompt_version: str | None
    model: str | None
    runtime_version: str | None
    plan_marker: str | None
    coverage: Coverage | None
    #: Drop every stored chunk first (the plan changed, or nothing is readable).
    reset_chunks: bool = False
    chunks: tuple[ChunkRecord, ...] = field(default=(), repr=False)
    #: After a synthesis: the digests it used (every other digest is dropped).
    keep_digests: frozenset[tuple[int, int]] | None = None
    #: `None`: the stored facts stand.
    facts: tuple[StoredFact, ...] | None = field(default=None, repr=False)
    #: `None`: the stored summary stands.
    summary: Summary | None = field(default=None, repr=False)
    dropped: Mapping[str, int] = field(default_factory=dict)
    calls: int = 0
    model_ms: int = 0
    started_at: datetime | None = None
    finished_at: datetime | None = None
    duration_ms: int = 0

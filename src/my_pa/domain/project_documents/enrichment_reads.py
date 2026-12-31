"""Client reads of whole-document enrichment, the pure half (EIX-2, PDI 7f).

EIX-1 (`domain.project_documents.enrichment`) stores, per extraction job of one
observed file, a model summary with its deterministic scope line, topics, the
key facts (literal values, each tied to the exact passage spans printing it),
the per-chunk notes and the coverage of what the model read. This module turns
those stored records into **organized evidence** for clients, who do the
reasoning: ranked, cited facts with coverage, currentness and conflicts marked.

**Status** (`served_status`), one closed value per file:

* `off` -- the enrichment switch is off and nothing is stored for this version;
* `pending` -- the switch is on and nothing is read yet (or no record);
* `partial` -- part of the document is read (notes in progress, an over-cap
  document summarised with a visible gap, or one summarised with parts the
  model could not read: `coverage.chunks_failed`);
* `enriched` -- every part read and summarised;
* `empty` -- the document has no usable passage;
* `failed` -- the job gave up (`retries_exhausted`). Like a stale record, a
  failed one serves **no** summary, topics or facts: what it stored before it
  failed is not vouched for as current;
* `stale` -- a record exists but was built from another input than the current
  extraction's (`classification.input_marker`), or the file's observation is
  not current. A stale record serves **no** summary, topics or facts: stale
  content is never served as current.

**Facts** are served with their citations in the platform's server-built form
(`domain.project_documents.citation`, WP-CITE): a native register file has no
Graph item or web URL, so its identity form is ``[{drive_id}/{path} |
file_{name} | {locator}]``, the register row's own identity (drive and path)
in the id part. Nothing here invents a format.

**Ranking.** The register shows a file's first `REGISTER_FACTS` facts
(structured facts and evidence items together) by kind priority
(`KIND_PRIORITY`), then stored order. A corpus search hit shows up to
`HIT_FACTS` facts of the same file matching the query's groups
(`reads.parse_query`), strongest first (`match_strength`). The facts read ranks
exact identifier and value matches first, then subject term matches, then the
recency of the file's observation; ties fall to a stable digest of the file and
the fact's stored order (`FactSortKey`). Numbers match across their printed
forms: thousands separators are dropped on both sides (`number_form`), so
`1250000` finds `$1,250,000` and `1,250,000` finds `1250000`; an exact value
compares the same way, currency symbols dropped too.

**Evidence first (EIX-1c).** The independent review R03 found the cited
passages dependable (quotes right in 186 of 187 rows) and the model's *reading*
of them not (subject, modality, unit, condition and polarity misread). So every
stored fact of a document that serves content is served by default as an
**evidence item** (`evidence_payload`): its quote, locator and WP-CITE
citation, with its kind as a search hint only, and none of the model's other
fields. Only **qualified** facts are served as **structured facts**
(`fact_payload`) with their model fields, each labelled `reading: "model"`,
`verified: false` (`MODEL_READING`): a fact whose kind is in
`MY_PA_PDI_ENRICHMENT_SERVE_KINDS` (default `identifier,date`) and whose
document's family is in `MY_PA_PDI_ENRICHMENT_SERVE_FAMILIES` (default every
family; `enrichment.family_of` follows the extractor id). A structured fact is
never repeated as an evidence item (`split_facts`). OCR'd identifiers and
amounts are never stored as facts at all (EIX-1b, `ocr_unverified`), so they
are neither.

**Model readings on request.** The summary, topics and section notes are model
readings: withheld by default (`MY_PA_PDI_ENRICHMENT_SERVE_SUMMARY_FAMILIES`,
default none) with `withheld: ["summary"]` and the reason
`unverified_reading` (`UNVERIFIED_REASON`). A read asked with
`include_model_reading=true` serves them for every family, and each evidence
item also carries the model's fields, all with the `MODEL_READING` labels.
Every response serving enrichment states the fixed `TRUST` note once. Stored
data is kept, so qualifying more kinds, families or summaries later needs no
re-run; a facts or document cursor is bound to the policy and the flag.
`serving_counts` projects stored records through a policy (counts only).

Every model-written string (summary, topics, notes, the model's fact fields) and
every document string (quote, citation) is `private_local`; interaction capture
omits them (`adapters.mcp_interaction_capture`). Nothing here reads a file, the
database or a model.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from functools import lru_cache
from types import MappingProxyType
from typing import Final

from my_pa.domain.project_documents.citation import cited_file
from my_pa.domain.project_documents.classification import Evidence
from my_pa.domain.project_documents.enrichment import (
    EXTRACTOR_IDS,
    FAMILIES,
    FactKind,
    JobState,
    family_of,
)
from my_pa.domain.project_documents.reads import (
    ParsedQuery,
    QueryGroup,
    QueryRefusedError,
    parse_query,
)
from my_pa.domain.project_documents.reads import _chunk_tokens as tokens_of

__all__ = [
    "DOCUMENT_FACT_PAGE",
    "ENRICHMENT_LABEL",
    "ENRICHMENT_METHOD",
    "HIT_FACTS",
    "KIND_PRIORITY",
    "MAX_SERVED_SUMMARY",
    "MODEL_READING",
    "REGISTER_FACTS",
    "SERVE_FAMILIES_DEFAULT",
    "SERVE_KINDS_DEFAULT",
    "SERVE_SUMMARY_FAMILIES_DEFAULT",
    "TRUST",
    "UNVERIFIED_REASON",
    "WITHHELD_REASON",
    "FactCandidate",
    "FactPosition",
    "FactSortKey",
    "NotesRecord",
    "ServedFact",
    "ServedStatus",
    "ServingPolicy",
    "StoredEnrichment",
    "Strength",
    "conflict_groups",
    "coverage_payload",
    "decode_position",
    "encode_position",
    "enrichment_block",
    "evidence_payload",
    "fact_payload",
    "fact_sort_key",
    "file_digest",
    "kind_rank",
    "match_strength",
    "matching_facts",
    "native_passage_citation",
    "number_form",
    "parse_label",
    "served_status",
    "serves_content",
    "serving_counts",
    "split_facts",
    "top_facts",
]

#: How many facts a register row shows; how many a corpus search hit shows.
REGISTER_FACTS: Final = 12
HIT_FACTS: Final = 5
#: The facts one `project_documents.document` page serves.
DOCUMENT_FACT_PAGE: Final = 200
#: The longest summary served (the model writes at most `enrichment_model.MAX_SUMMARY`).
MAX_SERVED_SUMMARY: Final = 1500
#: The one method EIX-1 writes.
ENRICHMENT_METHOD: Final = "local_model"
#: The label every served enrichment carries.
ENRICHMENT_LABEL: Final = (
    "cited document passages; model readings are unverified, verify against the quote"
)
#: EIX-1c E4: the one fixed trust note a response serving enrichment states once.
TRUST: Final = (
    "Quotes and locators are the document's own text. Model readings (summary, "
    "topics, section notes and every fact field but the quote and locator) are "
    "unverified: verify each against its quote."
)
#: EIX-1c E2/E3: the labels every served model reading carries.
MODEL_READING: Final[Mapping[str, object]] = MappingProxyType(
    {"reading": "model", "verified": False, "reading_status": "unverified"}
)
#: EIX-1c E3: why the summary, topics and notes are not served by default.
UNVERIFIED_REASON: Final = "unverified_reading"

#: Most useful first: what identifies, costs and dates a document, then the rest.
KIND_PRIORITY: Final[tuple[FactKind, ...]] = (
    FactKind.IDENTIFIER,
    FactKind.AMOUNT,
    FactKind.DATE,
    FactKind.QUANTITY,
    FactKind.REQUIREMENT,
    FactKind.DURATION,
    FactKind.PERCENTAGE,
    FactKind.PARTY,
    FactKind.PLACE,
    FactKind.OTHER,
)
_KIND_RANK: Final[Mapping[str, int]] = {kind.value: rank for rank, kind in enumerate(KIND_PRIORITY)}


def kind_rank(kind: str) -> int:
    """The kind's place in `KIND_PRIORITY` (an unknown kind sorts last)."""
    return _KIND_RANK.get(kind, len(KIND_PRIORITY))


class ServedStatus(StrEnum):
    """One file's served enrichment status (module docstring)."""

    ENRICHED = "enriched"
    PARTIAL = "partial"
    PENDING = "pending"
    EMPTY = "empty"
    FAILED = "failed"
    OFF = "off"
    STALE = "stale"
    #: EIX-1b: every part read, the summary refused twice; facts served, no summary.
    SUMMARY_UNAVAILABLE = "summary_unavailable"
    #: EIX-1b: neither half of the family was qualified. EIX-1c serves every
    #: content-serving file's evidence, so the reads no longer answer it; the
    #: value stays in the closed vocabulary.
    WITHHELD = "withheld"


#: EIX-1b F: the reason a withheld half was not served (no longer answered, as
#: `ServedStatus.WITHHELD`).
WITHHELD_REASON: Final = "not_qualified"
#: EIX-1c: the serving gates' defaults. Structured facts: the two kinds R03 found
#: dependable (identifier 86%, date 95%), of every family; summaries: none
#: (32% in R03) unless a read asks for model readings.
SERVE_FAMILIES_DEFAULT: Final = ",".join(FAMILIES)
SERVE_KINDS_DEFAULT: Final = "identifier,date"
SERVE_SUMMARY_FAMILIES_DEFAULT: Final = ""


def _names(raw: str, known: Sequence[str]) -> frozenset[str]:
    """Comma- or space-separated names; an unknown name qualifies nothing (fail closed)."""
    return frozenset(name for name in re.split(r"[\s,]+", raw.strip().casefold()) if name in known)


@dataclass(frozen=True, slots=True)
class ServingPolicy:
    """Which families' and kinds' facts are structured, and which families'
    summaries are served without `include_model_reading` (module docstring)."""

    families: frozenset[str]
    kinds: frozenset[str]
    summary_families: frozenset[str]

    @classmethod
    def parse(
        cls,
        families: str = SERVE_FAMILIES_DEFAULT,
        kinds: str = SERVE_KINDS_DEFAULT,
        summary_families: str = SERVE_SUMMARY_FAMILIES_DEFAULT,
    ) -> ServingPolicy:
        """The policy from its settings; an unknown name is ignored (it qualifies nothing)."""
        return cls(
            families=_names(families, FAMILIES),
            kinds=_names(kinds, [kind.value for kind in FactKind]),
            summary_families=_names(summary_families, FAMILIES),
        )

    @classmethod
    def everything(cls) -> ServingPolicy:
        """Every family and kind qualified (tests and an owner who widens everything)."""
        return cls(
            families=frozenset(FAMILIES),
            kinds=frozenset(kind.value for kind in FactKind),
            summary_families=frozenset(FAMILIES),
        )

    def facts_served(self, extractor_id: str | None) -> bool:
        """Whether this family's qualified kinds are served as structured facts."""
        return family_of(extractor_id or "none") in self.families

    def summary_served(self, extractor_id: str | None, *, model_reading: bool = False) -> bool:
        """Whether the summary, topics and notes are served: asked for, or qualified."""
        return model_reading or family_of(extractor_id or "none") in self.summary_families

    def kind_served(self, kind: str) -> bool:
        """Whether this kind is served as structured facts (of a qualified family)."""
        return kind in self.kinds

    def structured(self, extractor_id: str | None, kind: str) -> bool:
        """Whether a fact is served structured (E2), not as an evidence item (E1)."""
        return self.facts_served(extractor_id) and self.kind_served(kind)

    @property
    def served_kinds(self) -> tuple[str, ...]:
        return tuple(sorted(self.kinds))

    @property
    def fact_extractors(self) -> tuple[str, ...] | None:
        """The extractor ids whose documents' facts are served; `None` when every
        family is (an id outside the extractor registry is served only then)."""
        if self.families >= frozenset(FAMILIES):
            return None
        return tuple(e for e in EXTRACTOR_IDS if family_of(e) in self.families)

    @property
    def marker(self) -> str:
        """The policy's identity (a cursor is bound to it)."""
        return "|".join(
            (
                ",".join(sorted(self.families)),
                ",".join(sorted(self.kinds)),
                ",".join(sorted(self.summary_families)),
            )
        )

    def withheld(self, extractor_id: str | None, *, model_reading: bool = False) -> list[str]:
        """What of a content-serving file's enrichment is withheld: `summary` (its
        summary, topics and notes, reason `unverified_reading`) or nothing. Facts
        are never withheld: an unqualified one is served as an evidence item."""
        return [] if self.summary_served(extractor_id, model_reading=model_reading) else ["summary"]


@dataclass(frozen=True, slots=True)
class StoredEnrichment:
    """One stored enrichment job of the file's newest extraction, as a read sees it."""

    status: str
    input_marker: str
    #: The extraction job's current `input_marker`; `None` when the file's
    #: observation is not current (not hashed), which makes the record stale.
    current_marker: str | None
    tier: str | None
    complete: bool
    chars_total: int
    chars_read: int
    passages_total: int
    passages_read: int
    sections_total: int
    sections_read: int
    chunks_total: int
    chunks_done: int
    summary_text: str | None
    summary_scope: str | None
    summary_evidence: tuple[Mapping[str, object], ...]
    topics: tuple[str, ...]
    model_name: str | None
    prompt_version: str | None
    generated_at: datetime | None
    fact_count: int = 0
    conflict_count: int = 0
    #: Parts the model could not read (a visible gap; never `complete`).
    chunks_failed: int = 0

    @property
    def current(self) -> bool:
        return self.current_marker is not None and self.input_marker == self.current_marker


def served_status(record: StoredEnrichment | None, *, enabled: bool) -> ServedStatus:
    """The file's status (module docstring); `stale` before anything else a record says."""
    if record is None:
        return ServedStatus.PENDING if enabled else ServedStatus.OFF
    if not record.current:
        return ServedStatus.STALE
    if record.status == JobState.EMPTY.value:
        return ServedStatus.EMPTY
    if record.status == JobState.FAILED.value:
        return ServedStatus.FAILED
    if record.status == JobState.SUMMARY_UNAVAILABLE.value:
        return ServedStatus.SUMMARY_UNAVAILABLE
    if record.summary_scope is not None:
        return ServedStatus.ENRICHED if record.complete else ServedStatus.PARTIAL
    if record.chunks_done > 0 or record.fact_count > 0:
        return ServedStatus.PARTIAL
    return ServedStatus.PENDING


def serves_content(record: StoredEnrichment | None) -> bool:
    """Only a current record's summary, topics and facts are ever served, and never a
    failed one's (module docstring)."""
    return record is not None and record.current and record.status != JobState.FAILED.value


@dataclass(frozen=True, slots=True)
class ServedFact:
    """One stored, merged key fact of a job."""

    fact_id: str
    ordinal: int
    kind: str
    subject: str
    value: str
    unit: str | None
    date: date | None
    condition: str | None
    modality: str
    polarity: str
    conflict_group: str | None
    evidence: tuple[Evidence, ...]

    @property
    def quotes(self) -> tuple[str, ...]:
        return tuple(ref.quote for ref in self.evidence if ref.quote)


@dataclass(frozen=True, slots=True)
class FactCandidate:
    """One fact of a current enrichment, with its file's identity (the facts read)."""

    drive_id: str
    root_name: str
    root_kind: str
    workspace_id: str
    path: str
    version: str
    sha256: str
    observed_at: datetime | None
    extractor_id: str
    extractor_version: str
    enrichment_status: str
    summary_scope: str | None
    complete: bool
    fact: ServedFact


@dataclass(frozen=True, slots=True)
class NotesRecord:
    """One stored chunk's notes: the passages it read and the labels the notes cite."""

    chunk_index: int
    first_ordinal: int
    last_ordinal: int
    chars: int
    notes: str | None
    labels: tuple[str, ...]
    #: False: the model could not read this part (yet); no notes.
    read: bool = True


def _name(path: str) -> str:
    return path.rsplit("/", 1)[-1]


def native_passage_citation(drive_id: str, path: str, locator: str | None) -> dict[str, object]:
    """How a place in a register file is cited, to show and to hand in; without a place, not."""
    if not locator:
        return {"citation": None, "citation_tag": None}
    return cited_file(
        web_url=None, drive_id=drive_id, item_id=path, name=_name(path), locator=locator
    )


def _citations(fact: ServedFact, drive_id: str, path: str) -> list[dict[str, object]]:
    return [
        {
            "locator": ref.locator,
            "quote": ref.quote,
            "passage": ref.passage,
            **native_passage_citation(drive_id, path, ref.locator),
        }
        for ref in fact.evidence
    ]


def _reading(fact: ServedFact) -> dict[str, object]:
    """The model's reading of a fact's quote, labelled unverified (E2, E3)."""
    return {
        "subject": fact.subject,
        "value": fact.value,
        "unit": fact.unit,
        "date": None if fact.date is None else fact.date.isoformat(),
        "condition": fact.condition,
        "modality": fact.modality,
        "polarity": fact.polarity,
        "conflict_group": fact.conflict_group,
        **MODEL_READING,
    }


def fact_payload(fact: ServedFact, *, drive_id: str, path: str) -> dict[str, object]:
    """One structured fact (E2): the model's fields, labelled `reading: "model"`,
    `verified: false`, with every evidence span and its citations."""
    citations = _citations(fact, drive_id, path)
    first = next((item for item in citations if item["citation"]), {})
    return {
        "fact_id": fact.fact_id,
        "kind": fact.kind,
        **_reading(fact),
        "citations": citations,
        "citation": first.get("citation"),
        "citation_tag": first.get("citation_tag"),
    }


def evidence_payload(
    fact: ServedFact, *, drive_id: str, path: str, model_reading: bool = False
) -> dict[str, object]:
    """One evidence item (E1): the document's own text and where it stands -- the
    first quoted span's quote, locator and citation, every span in `citations` --
    and the kind as a search hint. With `model_reading` (E3) the model's fields
    too, labelled unverified; without, none of them."""
    citations = _citations(fact, drive_id, path)
    first = next((item for item in citations if item["quote"]), citations[0] if citations else {})
    item: dict[str, object] = {
        "fact_id": fact.fact_id,
        "kind": fact.kind,
        "quote": first.get("quote"),
        "locator": first.get("locator"),
        "citation": first.get("citation"),
        "citation_tag": first.get("citation_tag"),
        "citations": citations,
    }
    if model_reading:
        item.update(_reading(fact))
    return item


def split_facts(
    facts: Iterable[ServedFact], policy: ServingPolicy, extractor_id: str | None
) -> tuple[list[ServedFact], list[ServedFact]]:
    """`(structured, evidence)`, each in the given order: a fact is in exactly one."""
    structured: list[ServedFact] = []
    evidence: list[ServedFact] = []
    for fact in facts:
        (structured if policy.structured(extractor_id, fact.kind) else evidence).append(fact)
    return structured, evidence


def top_facts(facts: Iterable[ServedFact], limit: int = REGISTER_FACTS) -> list[ServedFact]:
    """The first `limit` facts by kind priority, then stored order."""
    return sorted(facts, key=lambda fact: (kind_rank(fact.kind), fact.ordinal))[:limit]


def coverage_payload(record: StoredEnrichment) -> dict[str, object]:
    return {
        "tier": record.tier,
        "complete": record.complete,
        "chars_total": record.chars_total,
        "chars_read": record.chars_read,
        "passages_total": record.passages_total,
        "passages_read": record.passages_read,
        "sections_total": record.sections_total,
        "sections_read": record.sections_read,
        "chunks_total": record.chunks_total,
        "chunks_done": record.chunks_done,
        "chunks_failed": record.chunks_failed,
    }


def _empty_block(status: ServedStatus) -> dict[str, object]:
    return {
        "status": status.value,
        "reason": None,
        "withheld": [],
        "summary": None,
        "summary_reading": None,
        "summary_scope": None,
        "topics": [],
        "facts": [],
        "evidence": [],
        "fact_count": 0,
        "conflict_count": 0,
        "coverage": None,
        "method": None,
        "model": None,
        "prompt_version": None,
        "generated_at": None,
        "label": None,
    }


def enrichment_block(
    record: StoredEnrichment | None,
    facts: Sequence[ServedFact],
    *,
    enabled: bool,
    drive_id: str,
    path: str,
    limit: int = REGISTER_FACTS,
    extractor_id: str | None = None,
    policy: ServingPolicy | None = None,
    model_reading: bool = False,
) -> dict[str, object]:
    """A file's served `enrichment` block: content only when current and not failed;
    the first `limit` facts split into structured `facts` and `evidence` items;
    the summary and topics only when served (module docstring)."""
    status = served_status(record, enabled=enabled)
    if record is None or not serves_content(record):
        return _empty_block(status)
    gate = policy if policy is not None else ServingPolicy.everything()
    withheld = gate.withheld(extractor_id, model_reading=model_reading)
    summarised = not withheld
    structured, evidence = split_facts(top_facts(facts, limit), gate, extractor_id)
    summary = (
        record.summary_text[:MAX_SERVED_SUMMARY] if summarised and record.summary_text else None
    )
    return {
        "status": status.value,
        "reason": UNVERIFIED_REASON if withheld else None,
        "withheld": withheld,
        "summary": summary,
        "summary_reading": dict(MODEL_READING) if summary is not None else None,
        "summary_scope": record.summary_scope,
        "topics": list(record.topics) if summarised else [],
        "facts": [fact_payload(fact, drive_id=drive_id, path=path) for fact in structured],
        "evidence": [
            evidence_payload(fact, drive_id=drive_id, path=path, model_reading=model_reading)
            for fact in evidence
        ],
        "fact_count": record.fact_count,
        "conflict_count": record.conflict_count,
        "coverage": coverage_payload(record),
        "method": ENRICHMENT_METHOD,
        "model": record.model_name,
        "prompt_version": record.prompt_version,
        "generated_at": None if record.generated_at is None else record.generated_at.isoformat(),
        "label": ENRICHMENT_LABEL,
    }


def conflict_groups(facts: Iterable[ServedFact]) -> list[dict[str, object]]:
    """Each conflict group with its facts' ids, in stored order (nothing reconciles them)."""
    groups: dict[str, list[ServedFact]] = {}
    for fact in facts:
        if fact.conflict_group is not None:
            groups.setdefault(fact.conflict_group, []).append(fact)
    return [
        {
            "conflict_group": group,
            "fact_ids": [fact.fact_id for fact in sorted(members, key=lambda f: f.ordinal)],
        }
        for group, members in sorted(
            groups.items(), key=lambda item: min(f.ordinal for f in item[1])
        )
    ]


# --- matching -------------------------------------------------------------------------

_SPACE: Final = re.compile(r"\s+")
#: A thousands separator between digits (the SQL coarse filter drops the same).
_THOUSANDS: Final = re.compile(r"(?<=\d)[,'\u00a0\u202f\u2009](?=\d{3}(?!\d))")
_CURRENCY: Final = re.compile(r"[$\u20ac\u00a3\u00a5]")


def _norm(value: str | None) -> str:
    return "" if value is None else _SPACE.sub(" ", value).strip().casefold()


def number_form(text: str) -> str:
    """`text` with thousands separators between digits dropped (`1,250,000` -> `1250000`)."""
    return _THOUSANDS.sub("", text)


def _exact_form(value: str | None) -> str:
    return _norm(_CURRENCY.sub("", number_form(value or "")))


def _tokens(text: str) -> tuple[str, ...]:
    """The text's tokens, then its number form's when that differs (a separator
    token never joins the two: the field is matched as one token sequence)."""
    raw = tokens_of(text)
    folded = tokens_of(number_form(text))
    return raw if folded == raw else (*raw, "", *folded)


def _contains(field: tuple[str, ...], form: tuple[str, ...]) -> bool:
    width = len(form)
    if not width or width > len(field):
        return False
    return any(field[at : at + width] == form for at in range(len(field) - width + 1))


def _group_in(group: QueryGroup, field: tuple[str, ...]) -> bool:
    if any(_contains(field, form) for form in group.forms):
        return True
    return bool(group.parts) and all(
        any(_contains(field, form) for form in part) for part in group.parts
    )


@dataclass(frozen=True, slots=True, order=True)
class Strength:
    """How strongly one fact matches a query; greater is stronger."""

    #: 2: the value is the query exactly and the fact an identifier; 1: the value
    #: is the query exactly; 0: neither.
    exact: int
    #: Query groups found in the value, in the subject, in the quotes.
    value_groups: int
    subject_groups: int
    quote_groups: int


@lru_cache(maxsize=256)
def _variants(query: ParsedQuery) -> tuple[ParsedQuery, ...]:
    """The query, then (when it differs) the query with its number forms folded."""
    folded = number_form(query.text)
    if folded == query.text:
        return (query,)
    try:
        return (query, parse_query(folded))
    except QueryRefusedError:
        return (query,)


def _best(fact: ServedFact, query: ParsedQuery) -> tuple[Strength, ParsedQuery] | None:
    """The strongest match of `fact` to the query or its folded variant, and which."""
    best: tuple[Strength, ParsedQuery] | None = None
    for variant in _variants(query):
        strength = _strength(fact, variant)
        if strength is not None and (best is None or strength > best[0]):
            best = (strength, variant)
    return best


def match_strength(fact: ServedFact, query: ParsedQuery) -> Strength | None:
    """`None` unless every required group of the query (or of its number-folded form,
    `number_form`) stands, as whole tokens, in the subject, value, condition or a
    quote of `fact`; else how strongly it matches."""
    found = _best(fact, query)
    return None if found is None else found[0]


def _strength(fact: ServedFact, query: ParsedQuery) -> Strength | None:
    value = _tokens(fact.value)
    subject = _tokens(fact.subject)
    quotes = tuple(token for quote in fact.quotes for token in (*_tokens(quote), ""))
    condition = _tokens(fact.condition or "")
    fields = (value, subject, quotes, condition)
    for group in query.required:
        if not any(_group_in(group, field) for field in fields):
            return None
    exact = 0
    if _norm(fact.value) == _norm(query.exact) or (
        _exact_form(fact.value) and _exact_form(fact.value) == _exact_form(query.exact)
    ):
        exact = 2 if fact.kind == FactKind.IDENTIFIER.value else 1
    return Strength(
        exact=exact,
        value_groups=sum(1 for group in query.groups if _group_in(group, value)),
        subject_groups=sum(1 for group in query.groups if _group_in(group, subject)),
        quote_groups=sum(1 for group in query.groups if _group_in(group, quotes)),
    )


def matching_facts(
    facts: Iterable[ServedFact], query: ParsedQuery, limit: int = HIT_FACTS
) -> list[ServedFact]:
    """The facts matching `query`, strongest first, then stored order; at most `limit`."""
    scored = [(strength, fact) for fact in facts if (strength := match_strength(fact, query))]
    scored.sort(key=lambda item: (item[0], -item[1].ordinal), reverse=True)
    return [fact for _strength, fact in scored[:limit]]


# --- the facts read's order and cursor ------------------------------------------------


def file_digest(drive_id: str, path: str) -> str:
    """A stable, compact tie-breaker for one file (never shown as an identity)."""
    return hashlib.sha256(f"{drive_id}\x00{path}".encode()).hexdigest()[:24]


#: `(tier, -subject groups, -observed microseconds, file digest, fact ordinal)`;
#: ascending is the served order.
type FactSortKey = tuple[int, int, int, str, int]


def fact_sort_key(
    fact: ServedFact,
    query: ParsedQuery | None,
    *,
    observed_at: datetime | None,
    drive_id: str,
    path: str,
) -> FactSortKey | None:
    """The facts read's order (module docstring); `None` when `fact` does not match.

    Tiers: 0 an identifier whose value is the query, 1 another exact value, 2 every
    query group in the value, 3 every group in the subject, 4 the groups spread
    over the subject, value, condition and quotes; without a query every fact is
    tier 0 and the order is recency.
    """
    recency = 0 if observed_at is None else int(observed_at.timestamp() * 1_000_000)
    stable = (file_digest(drive_id, path), fact.ordinal)
    if query is None:
        return (0, 0, -recency, *stable)
    found = _best(fact, query)
    if found is None:
        return None
    strength, query = found
    required = len(query.required)
    value = _tokens(fact.value)
    subject = _tokens(fact.subject)
    if strength.exact:
        tier = 2 - strength.exact
    elif all(_group_in(group, value) for group in query.required) and required:
        tier = 2
    elif all(_group_in(group, subject) for group in query.required) and required:
        tier = 3
    else:
        tier = 4
    return (tier, -strength.subject_groups, -recency, *stable)


@dataclass(frozen=True, slots=True)
class FactPosition:
    """A facts-read cursor: the request's digest and the last served sort key."""

    digest: str
    key: FactSortKey


def encode_position(position: FactPosition) -> str:
    raw = json.dumps([position.digest, *position.key], separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_position(value: str) -> FactPosition | None:
    """The cursor, or `None` when it is not one this module wrote."""
    try:
        padded = value + "=" * (-len(value) % 4)
        parts = json.loads(base64.urlsafe_b64decode(padded.encode()).decode())
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(parts, list) or len(parts) != 6:
        return None
    digest, tier, hits, recency, stable, ordinal = parts
    if not (isinstance(digest, str) and isinstance(stable, str)):
        return None
    numbers = (tier, hits, recency, ordinal)
    if not all(type(number) is int for number in numbers):
        return None
    return FactPosition(digest=digest, key=(tier, hits, recency, stable, ordinal))


# --- notes labels ---------------------------------------------------------------------

_PASSAGE_LABEL: Final = re.compile(r"\AP([0-9]+)(?:\.[0-9]+)?\Z")


def parse_label(label: str) -> int | None:
    """The passage ordinal a `P<ordinal>` or `P<ordinal>.<part>` label names, else `None`."""
    found = _PASSAGE_LABEL.match(label)
    return None if found is None else int(found.group(1))


# --- EIX-1c: what a policy serves (counts only) -----------------------------------------


def serving_counts(
    documents: Iterable[tuple[StoredEnrichment | None, str | None, Sequence[ServedFact]]],
    policy: ServingPolicy,
    *,
    model_reading: bool = False,
) -> dict[str, object]:
    """Counts of what the reads would serve of stored records under `policy`.

    `documents`: per document, its stored record (`None`: nothing stored), its
    extractor id and every stored fact of it. A document serves content only
    when `serves_content` (current, not failed); each of its facts is then one
    structured fact or one evidence item (`split_facts`), counted in total, per
    family (`enrichment.family_of`) and per kind. Summaries count as served when
    the record has one and the policy (or `model_reading`) serves it. Counts
    only: no text of any record or fact is returned.
    """
    by_family: dict[str, dict[str, int]] = {}
    by_kind: dict[str, dict[str, int]] = {}
    not_serving: dict[str, int] = {}
    totals = {
        "documents": 0,
        "documents_serving": 0,
        "evidence": 0,
        "structured": 0,
        "summaries_served": 0,
        "summaries_withheld": 0,
    }
    for record, extractor_id, facts in documents:
        totals["documents"] += 1
        if record is None or not serves_content(record):
            status = served_status(record, enabled=True).value
            not_serving[status] = not_serving.get(status, 0) + 1
            continue
        totals["documents_serving"] += 1
        family = family_of(extractor_id or "none")
        row = by_family.setdefault(
            family,
            {"documents": 0, "evidence": 0, "structured": 0, "summaries_served": 0},
        )
        row["documents"] += 1
        structured, evidence = split_facts(facts, policy, extractor_id)
        for name, members in (("structured", structured), ("evidence", evidence)):
            totals[name] += len(members)
            row[name] += len(members)
            for fact in members:
                kind = by_kind.setdefault(fact.kind, {"evidence": 0, "structured": 0})
                kind[name] += 1
        if record.summary_text:
            if policy.summary_served(extractor_id, model_reading=model_reading):
                totals["summaries_served"] += 1
                row["summaries_served"] += 1
            else:
                totals["summaries_withheld"] += 1
    return {
        **totals,
        "documents_not_serving": dict(sorted(not_serving.items())),
        "by_family": dict(sorted(by_family.items())),
        "by_kind": dict(sorted(by_kind.items(), key=lambda item: (kind_rank(item[0]), item[0]))),
        "policy": policy.marker,
        "model_reading": model_reading,
    }
